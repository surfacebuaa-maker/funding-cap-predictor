"""Offline automated tests covering 28+ funding-cap scenarios, independent reference formulas,
native premium adapters, non-silent degradation, closing boundaries, expiry rollover, and UI invariants.
"""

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
SVG_JS_URI = (REPO_ROOT / "js" / "svg.js").as_uri()
APP_JS_URI = (REPO_ROOT / "js" / "app.js").as_uri()

FIXED_NOW_MS = 1797913800000  # 2026-12-22T04:30:00Z
T_END_8H_MS = 1797926400000   # 2026-12-22T08:00:00Z
T_START_8H_MS = T_END_8H_MS - 8 * 3600000
T_END_4H_MS = 1797926400000
T_START_4H_MS = T_END_4H_MS - 4 * 3600000
T_END_1H_MS = 1797915600000   # 2026-12-22T05:00:00Z
T_START_1H_MS = T_END_1H_MS - 3600000

EXPECTED_EXCHANGES = ("binance", "bybit", "aster", "okx", "gate", "bitget", "hyperliquid")

# Deterministic compact regression sample: Binance BTWUSDT 2026-12-21 12:00 UTC 1h (settled -2.000000%).
BTW_START_MS = 1797850800000
BTW_END_MS = 1797854400000
BTW_CLOSES_60 = [
    -0.23648292, -0.23259009, -0.21737761, -0.19979821, -0.18237005, -0.17866854,
    -0.18074882, -0.18359260, -0.19372420, -0.19889471, -0.19201855, -0.20174915,
    -0.20019951, -0.20088706, -0.19124019, -0.16671504, -0.16068002, -0.17227466,
    -0.16375783, -0.15351477, -0.16293165, -0.15298102, -0.14646029, -0.14346842,
    -0.14179799, -0.14164598, -0.15147106, -0.15287017, -0.13330799, -0.13442983,
    -0.14913840, -0.16031745, -0.17201456, -0.19304110, -0.20702902, -0.20940466,
    -0.19865752, -0.21780552, -0.19342551, -0.16365951, -0.14571986, -0.16298761,
    -0.16826310, -0.16632625, -0.16769404, -0.13956359, -0.13976422, -0.12924478,
    -0.10131347, -0.11515413, -0.08010982, -0.10153579, -0.08317175, -0.08442370,
    -0.08285599, -0.09571602, -0.10256598, -0.11193589, -0.11978448, -0.11413861,
]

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


def independent_rate(p_bar: float, n: float, i8: float, f_min: float, f_max: float, d: float = 0.0005) -> float:
    if p_bar < i8 - d:
        adj = p_bar + d
    elif p_bar > i8 + d:
        adj = p_bar - d
    else:
        adj = i8
    raw = adj * (n / 8.0)
    return f_max if raw > f_max else (f_min if raw < f_min else raw)


def run_js_harness(body_js: str, payload: Dict[str, Any] | None = None, now_ms: int = FIXED_NOW_MS) -> Any:
    driver = f"""
{JS_SHIM_PREAMBLE}
Date.now = () => {now_ms};
import {{
  EXCHANGE_ORDER,
  fetchExchange,
  invalidateExchangeCache,
  normalizeBaseSymbol,
}} from "{EXCHANGES_JS_URI}";
import {{
  getWeightMode,
  computeFundingFromPbar,
  computeCriticalPbars,
  solveRequiredRemainingPremium,
  computeWeightedPremiumState,
  computeLinearTwapState,
  computeEqualWeightState,
  computeHyperliquidState,
  evaluateMarketPrediction,
  formatExactPctNumber,
  formatOneSidedBoundPct,
  getCriticalDigits,
  getFundingLimitStatus,
  roundBoundPct,
  roundCriticalPct,
  validatePeriodConsistency,
}} from "{MATH_JS_URI}";
import {{ renderPremiumSvg }} from "{SVG_JS_URI}";

const INPUT = {json.dumps(payload or {})};
const REQUEST_URLS = [];
const clean = (x) => (typeof x === "number" && !Number.isFinite(x) ? null : x);

function makeResp(body, status = 200, headers = {{}}) {{
  return {{
    ok: status >= 200 && status < 300,
    status,
    headers: {{ get(k) {{ return headers[k] ?? headers[String(k).toLowerCase()] ?? null; }} }},
    async json() {{ return body; }},
  }};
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
    emit({{ __error: err && err.stack ? err.stack : String(err) }});
  }}
}})();
"""
    _, data = vf.run_js_module(driver, timeout=20)
    if isinstance(data, dict) and "__error" in data:
        raise AssertionError(f"JS harness error: {data['__error']}")
    return data


def run_app_scenario(search: str, action_js: str = "", now_ms: int = FIXED_NOW_MS) -> Dict[str, Any]:
    driver = f"""
{JS_SHIM_PREAMBLE}
Date.now = () => {now_ms};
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
      for (const [k, v] of this.map.entries()) parts.push(encodeURIComponent(k) + "=" + encodeURIComponent(v));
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
      const schemeIdx = this.base.indexOf("://");
      const slashIdx = schemeIdx >= 0 ? this.base.indexOf("/", schemeIdx + 3) : this.base.indexOf("/");
      this.pathname = slashIdx >= 0 ? this.base.slice(slashIdx) : "/";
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
    this.parentNode = null;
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
    child.parentNode = this;
    this.children.push(child);
    return child;
  }}
  insertBefore(child, ref) {{
    child.parentNode = this;
    const idx = this.children.indexOf(ref);
    if (idx < 0) this.children.push(child);
    else this.children.splice(idx, 0, child);
    return child;
  }}
  remove() {{
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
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
  querySelectorAll(sel) {{
    const m = String(sel).match(/^tr\\[data-exchange-id="([^"]+)"\\]$/);
    if (m) {{
      return this.children.filter((c) => c.dataset && c.dataset.exchangeId === m[1]);
    }}
    return [];
  }}
  focus() {{ this.focused += 1; }}
}}

const ELEMENT_MAP = new Map();
const getEl = (id) => {{
  if (!ELEMENT_MAP.has(id)) ELEMENT_MAP.set(id, new FakeNode("div"));
  return ELEMENT_MAP.get(id);
}};
getEl("symbol-input").value = "";
getEl("clear-input-btn").hidden = true;
getEl("recent-group").hidden = true;
getEl("scenario-slider").value = "0";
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
globalThis.window = {{
  location: {{ href: "https://surfacebuaa-maker.github.io/funding-cap-predictor/" + INITIAL_SEARCH, search: INITIAL_SEARCH }},
  history: {{
    replaceState(_s, _t, nextUrl) {{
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
  querySelector(sel) {{ return sel === 'meta[name="theme-color"]' ? META_THEME : null; }},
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
  return {{ ok: false, status: 500, headers: {{ get() {{ return null; }} }}, async json() {{ return {{}}; }} }};
}};

const tick = () => new Promise((r) => Promise.resolve().then(() => Promise.resolve().then(r)));
function emit(obj) {{
  const out = JSON.stringify(obj);
  if (typeof print === "function") print(out);
  else console.log(out);
}}

(async () => {{
  try {{
    await import("{APP_JS_URI}");
    await tick(); await tick();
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
    emit({{ __error: err && err.stack ? err.stack : String(err) }});
  }}
}})();
"""
    _, data = vf.run_js_module(driver, timeout=20)
    if isinstance(data, dict) and "__error" in data:
        raise AssertionError(f"JS app harness error: {data['__error']}")
    return data


class TestVerifyFormulasParity(unittest.TestCase):
    def test_js_python_parity_suite(self) -> None:
        res = vf.verify_js_math_parity()
        self.assertTrue(res["ok"], res.get("reason", "JS/Python parity failed"))
        self.assertGreaterEqual(res["cases"], 35)
        self.assertLess(res["max_abs_err"], 1e-12)


class Test28CoreScenariosMath(unittest.TestCase):
    def test_01_02_03_04_05_weight_policies_and_btw_regression(self) -> None:
        """Scenarios 1-5: Binance/Aster 1h equal, Binance/Aster 4h/8h linear, Bybit 1h linear, HL 5s equal."""
        body = """
const modes = {
  bn1: getWeightMode("binance", 1),
  bn4: getWeightMode("binance", 4),
  bn8: getWeightMode("binance", 8),
  as1: getWeightMode("aster", 1),
  as4: getWeightMode("aster", 4),
  as8: getWeightMode("aster", 8),
  by1: getWeightMode("bybit", 1),
  by4: getWeightMode("bybit", 4),
  hl1: getWeightMode("hyperliquid", 1),
};
const btwSamples = INPUT.btw.map((p, i) => ({ ts: INPUT.btwStart + i * 60000, closeTimeMs: INPUT.btwStart + (i + 1) * 60000 - 1, p }));
const eqFull = computeWeightedPremiumState(btwSamples, 1, { tStartMs: INPUT.btwStart, weightMode: "equal", nowMs: INPUT.btwEnd });
const linFull = computeWeightedPremiumState(btwSamples, 1, { tStartMs: INPUT.btwStart, weightMode: "linear", nowMs: INPUT.btwEnd });
const predEqFull = evaluateMarketPrediction({ ...eqFull, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: INPUT.btw[59] });
const predLinFull = evaluateMarketPrediction({ ...linFull, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: INPUT.btw[59] });

const btw30 = btwSamples.slice(0, 30);
const eq30 = computeWeightedPremiumState(btw30, 1, { tStartMs: INPUT.btwStart, weightMode: "equal", nowMs: INPUT.btwStart + 30 * 60000 });
const lin30 = computeWeightedPremiumState(btw30, 1, { tStartMs: INPUT.btwStart, weightMode: "linear", nowMs: INPUT.btwStart + 30 * 60000 });
const predEq30 = evaluateMarketPrediction({ ...eq30, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: -0.15 });
const predLin30 = evaluateMarketPrediction({ ...lin30, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: -0.15 });

const hl = computeHyperliquidState(0.0005, 0.004, INPUT.btwStart + 1800000);
emit({ modes, eqFull, linFull, predEqFull, predLinFull, eq30, lin30, predEq30, predLin30, hl });
"""
        data = run_js_harness(body, {"btw": BTW_CLOSES_60, "btwStart": BTW_START_MS, "btwEnd": BTW_END_MS})
        self.assertEqual(data["modes"]["bn1"], "equal")
        self.assertEqual(data["modes"]["as1"], "equal")
        self.assertEqual(data["modes"]["bn4"], "linear")
        self.assertEqual(data["modes"]["bn8"], "linear")
        self.assertEqual(data["modes"]["as4"], "linear")
        self.assertEqual(data["modes"]["as8"], "linear")
        self.assertEqual(data["modes"]["by1"], "linear")
        self.assertEqual(data["modes"]["by4"], "linear")
        self.assertEqual(data["modes"]["hl1"], "equal")

        # Compare against independent naive calculations for BTWUSDT 12-21 12:00 UTC.
        eq_avg = sum(BTW_CLOSES_60) / 60.0
        lin_avg = sum((i + 1) * p for i, p in enumerate(BTW_CLOSES_60)) / (60 * 61 / 2.0)
        self.assertAlmostEqual(data["predEqFull"]["fPred"], independent_rate(eq_avg, 1, 0.0001, -0.02, 0.02), places=12)
        self.assertAlmostEqual(data["predEqFull"]["fPred"], -0.01982377, places=6)
        self.assertAlmostEqual(data["predLinFull"]["fPred"], independent_rate(lin_avg, 1, 0.0001, -0.02, 0.02), places=12)
        self.assertAlmostEqual(data["predLinFull"]["fPred"], -0.01776745, places=6)

        # At 30/60 minutes: equal weight leaves 50%, linear leaves 74.5902%.
        self.assertAlmostEqual(data["eq30"]["wRem"] / data["eq30"]["wTot"], 0.5, places=12)
        self.assertAlmostEqual(data["predEq30"]["pFloor"], -0.14537837, places=6)
        self.assertAlmostEqual(data["predEq30"]["fPred"], -0.02, places=12)
        self.assertAlmostEqual(data["lin30"]["wRem"] / data["lin30"]["wTot"], 1365 / 1830, places=12)
        self.assertAlmostEqual(data["predLin30"]["pFloor"], -0.16008617, places=6)
        self.assertAlmostEqual(data["predLin30"]["fPred"], -0.01905959, places=6)

        # HL 5s equal weight: M=720, k=360 at 30m.
        self.assertEqual(data["hl"]["M"], 720)
        self.assertEqual(data["hl"]["k"], 360)
        self.assertIsNone(data["hl"]["observedCount"])
        self.assertTrue(data["hl"]["sampleCountIsEstimated"])

    def test_06_07_08_09_10_critical_roundtrip_perturbation_asymmetric_zero_interest(self) -> None:
        """Scenarios 6-10: cap/floor round-trip, tiny perturbations, asymmetric limits, zero interest."""
        for n in (1, 2, 4, 8):
            for i8 in (0.0, 0.0001):
                for f_min, f_max in ((-0.02, 0.02), (-0.02, 0.005), (-0.003, 0.015), (-0.00025, 0.00025)):
                    if n == 8 and f_max == 0.00025 and i8 == 0.0001:
                        # Regular band check holds since 0.00025 > 0.0001
                        pass
                    for weight_mode in ("equal", "linear"):
                        m = n * 60
                        k = m // 2
                        w_tot = float(m if weight_mode == "equal" else m * (m + 1) / 2.0)
                        w_past = float(k if weight_mode == "equal" else k * (k + 1) / 2.0)
                        w_rem = w_tot - w_past
                        s_past = w_past * 0.001
                        base = {
                            "weightMode": weight_mode,
                            "intervalHours": n,
                            "interest8h": i8,
                            "fMin": f_min,
                            "fMax": f_max,
                            "M": m,
                            "k": k,
                            "wTot": w_tot,
                            "wPast": w_past,
                            "wRem": w_rem,
                            "sPast": s_past,
                            "pNow": 0.0,
                        }
                        ev = vf.py_eval_prediction(base)
                        p_cap, p_flr = ev["pCap"], ev["pFloor"]
                        f_at_cap = independent_rate((s_past + w_rem * p_cap) / w_tot, n, i8, f_min, f_max)
                        f_below_cap = independent_rate((s_past + w_rem * (p_cap - 1e-6)) / w_tot, n, i8, f_min, f_max)
                        f_above_cap = independent_rate((s_past + w_rem * (p_cap + 1e-6)) / w_tot, n, i8, f_min, f_max)
                        self.assertAlmostEqual(f_at_cap, f_max, places=12)
                        self.assertLess(f_below_cap, f_max)
                        self.assertAlmostEqual(f_above_cap, f_max, places=12)

                        f_at_flr = independent_rate((s_past + w_rem * p_flr) / w_tot, n, i8, f_min, f_max)
                        f_above_flr = independent_rate((s_past + w_rem * (p_flr + 1e-6)) / w_tot, n, i8, f_min, f_max)
                        f_below_flr = independent_rate((s_past + w_rem * (p_flr - 1e-6)) / w_tot, n, i8, f_min, f_max)
                        self.assertAlmostEqual(f_at_flr, f_min, places=12)
                        self.assertGreater(f_above_flr, f_min)
                        self.assertAlmostEqual(f_below_flr, f_min, places=12)

    def test_11_12_13_14_15_16_period_timing_unclosed_and_wrem_zero(self) -> None:
        """Scenarios 11-16: start, 50%, last 1m, last 5s, unclosed 60th bar (BTW 11:59:05), W_rem=0 vs settled."""
        body = """
const t0 = INPUT.btwStart;
const tEnd = INPUT.btwEnd;
const btwAll = INPUT.btw.map((p, i) => ({ ts: t0 + i * 60000, closeTimeMs: t0 + (i + 1) * 60000 - 1, p }));
// 11. Period start (10s elapsed, 0 closed bars, 1 provisional bar)
const stStart = computeWeightedPremiumState([btwAll[0]], 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 10000 });
const prStart = evaluateMarketPrediction({ ...stStart, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: stStart.provisionalPremium });

// 12. 50% elapsed (30 closed)
const stHalf = computeWeightedPremiumState(btwAll.slice(0, 30), 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 1805000 });

// 13 & 15. Last 1 minute / unclosed 60th candle at 11:59:05 (55s left)
const stUnclosed = computeWeightedPremiumState(btwAll, 1, { tStartMs: t0, weightMode: "equal", nowMs: tEnd - 55000 });
const prUnclosed = evaluateMarketPrediction({ ...stUnclosed, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: stUnclosed.provisionalPremium });

// 14. Last 5 seconds left (11:59:55) -> 59 closed, 60th still unclosed!
const stLast5s = computeWeightedPremiumState(btwAll, 1, { tStartMs: t0, weightMode: "equal", nowMs: tEnd - 5000 });
const prLast5s = evaluateMarketPrediction({ ...stLast5s, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: stLast5s.provisionalPremium });

// 16a. W_rem=0 sampling complete, awaiting settlement
const stDone = computeWeightedPremiumState(btwAll, 1, { tStartMs: t0, weightMode: "equal", nowMs: tEnd + 1000 });
const prDone = evaluateMarketPrediction({ ...stDone, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: -0.1 });

// 16b. Settled record confirmed
const prSettled = evaluateMarketPrediction({ ...stDone, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: 0.5, isSettled: true, settledFundingRate: -0.02 });

emit({ stStart, prStart, stHalf, stUnclosed, prUnclosed, stLast5s, prLast5s, stDone, prDone, prSettled });
"""
        data = run_js_harness(body, {"btw": BTW_CLOSES_60, "btwStart": BTW_START_MS, "btwEnd": BTW_END_MS})
        self.assertTrue(data["stStart"]["dataSufficient"])
        self.assertEqual(data["stStart"]["k"], 0)
        self.assertEqual(data["stStart"]["wRem"], 60)
        self.assertEqual(data["stStart"]["provisionalCount"], 1)
        self.assertEqual(data["prStart"]["statusCode"], "cap_neg")

        self.assertEqual(data["stHalf"]["k"], 30)
        self.assertEqual(data["stHalf"]["wRem"], 30)

        # Unclosed 60th bar at 11:59:05 MUST NOT lock!
        self.assertEqual(data["stUnclosed"]["k"], 59)
        self.assertEqual(data["stUnclosed"]["wRem"], 1)
        self.assertEqual(data["stUnclosed"]["provisionalCount"], 1)
        self.assertFalse(data["stUnclosed"]["isSamplingComplete"])
        self.assertFalse(data["prUnclosed"]["isLocked"])
        self.assertNotIn("已锁定", data["prUnclosed"]["statusLabel"])

        # Last 5s still leaves slot 60 unclosed!
        self.assertEqual(data["stLast5s"]["k"], 59)
        self.assertEqual(data["stLast5s"]["wRem"], 1)
        self.assertFalse(data["prLast5s"]["isLocked"])

        # W_rem=0 distinguishes awaiting settlement vs confirmed settled.
        self.assertEqual(data["stDone"]["wRem"], 0)
        self.assertTrue(data["stDone"]["isSamplingComplete"])
        self.assertEqual(data["prDone"]["statusCode"], "awaiting_settlement")
        self.assertEqual(data["prDone"]["statusLabel"], "采样完成，等待结算")
        self.assertEqual(data["prSettled"]["statusCode"], "settled")
        self.assertEqual(data["prSettled"]["statusLabel"], "已结算")
        self.assertAlmostEqual(data["prSettled"]["fPred"], -0.02, places=12)

    def test_17_18_19_21_empty_nan_null_duplicates_and_gaps(self) -> None:
        """Scenarios 17, 18, 19, 21: empty data, NaN/null/'', unordered/duplicate ts, leading/interior/trailing gaps."""
        body = """
const t0 = INPUT.tStart;
// 17. Empty series when 59 min elapsed -> insufficient, NEVER 0/normal
const stEmpty = computeWeightedPremiumState([], 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 3545000 });
const prEmpty = evaluateMarketPrediction({ ...stEmpty, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: NaN });

// 18. null / "" / undefined / NaN / false MUST NOT coerce to 0
const stBad = computeWeightedPremiumState([
  { ts: t0, p: null },
  { ts: t0 + 60000, p: "" },
  { ts: t0 + 120000, p: undefined },
  { ts: t0 + 180000, p: NaN },
  { ts: t0 + 240000, p: false },
], 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 305000 });

// 19. Unordered + duplicate non-exact-minute timestamps (latest raw ts wins within slot)
const stDup = computeWeightedPremiumState([
  { ts: t0 + 120000 + 2000, p: 0.003 },
  { ts: t0 + 5000, p: 0.001 },
  { ts: t0 + 45000, p: 0.009 },
  { ts: t0 + 60000 + 10000, p: 0.002 },
], 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 185000 });

// 21a. Only minutes 51..53 observed -> NO backward fill, trailing NOT treated as future, insufficient!
const stOnly5153 = computeWeightedPremiumState([
  { ts: t0 + 50 * 60000, p: -0.08 },
  { ts: t0 + 51 * 60000, p: -0.08 },
  { ts: t0 + 52 * 60000, p: -0.08 },
], 1, { tStartMs: t0, weightMode: "equal", nowMs: t0 + 3545000 });
const prOnly5153 = evaluateMarketPrediction({ ...stOnly5153, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: -0.08 });

// 21b. Small interior gap (1 missing minute out of 12) -> forward-filled transparently
const intSamples = [];
for (let i = 0; i < 12; i++) {
  if (i === 5) continue;
  intSamples.push({ ts: t0 + i * 60000, p: 0.001 * (i + 1) });
}
const stSmallGap = computeWeightedPremiumState(intSamples, 1, { tStartMs: t0, weightMode: "linear", nowMs: t0 + 12 * 60000 + 5000 });

// 21c. Audit counterexample: p_cap = -0.001%, p_now = -0.020% MUST NOT claim "大概率锁定"
const wTot = 115440, wPast = 64980, wRem = wTot - wPast;
const prCounter = evaluateMarketPrediction({
  intervalHours: 8, interest8h: 0.0001, fMax: 0.003, fMin: -0.003,
  wTot, wPast, wRem, sPast: 0.0035 * wTot + 0.00001 * wRem, pNow: -0.0002,
});

// 25. Hyperliquid deadzone (90% elapsed -> ±0.45% range) & capped one-sided conservative bounds & k=0 capped
const hlDeadSt = computeHyperliquidState(0.0000125, 0.0, t0 + 3240000);
const hlDeadPr = evaluateMarketPrediction({ ...hlDeadSt, isHyperliquid: true, hlDeadzone: true });
const hlCapPosSt = computeHyperliquidState(0.005, 0.06, t0 + 1800000);
const hlCapPosPr = evaluateMarketPrediction({ ...hlCapPosSt, isHyperliquid: true, hlCapped: true });
const hlCapNegSt = computeHyperliquidState(-0.005, -0.06, t0 + 1800000);
const hlCapNegPr = evaluateMarketPrediction({ ...hlCapNegSt, isHyperliquid: true, hlCapped: true });
const hlCapK0St = computeHyperliquidState(0.005, 0.06, t0);

// 21d. Large interior gap (>5), fill ratio >10%, coverage <80%, proxy W_rem=0 cannot confirm lock
const largeGapSamples = [];
for (let i = 0; i < 20; i++) {
  if (i >= 5 && i <= 10) continue; // 6 consecutive missing interior bars (>5)
  largeGapSamples.push({ ts: t0 + i * 60000, p: 0.002 });
}
const stLargeGap = computeWeightedPremiumState(largeGapSamples, 1, { tStartMs: t0, weightMode: "linear", nowMs: t0 + 20 * 60000 + 5000 });
const proxyDonePr = evaluateMarketPrediction({
  weightMode: "linear", intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02,
  M: 60, k: 60, wTot: 1830, wPast: 1830, wRem: 0, sPast: 1830 * 0.06, pBarPast: 0.06, pNow: 0.06,
  isSamplingComplete: true, isProxy: true,
});

// Fill ratio >10% (2 interior single-bar gaps in 12 bars -> 2/12 = 16.7% > 10%)
const highFillSamples = [];
for (let i = 0; i < 12; i++) {
  if (i === 3 || i === 7) continue;
  highFillSamples.push({ ts: t0 + i * 60000, p: 0.002 });
}
const stHighFill = computeWeightedPremiumState(highFillSamples, 1, { tStartMs: t0, weightMode: "linear", nowMs: t0 + 12 * 60000 + 5000 });

// SVG smoke check (CSS vars only, no fixed dark hex)
const svg = renderPremiumSvg({
  series: stSmallGap.series, pBarPast: stSmallGap.pBarPast, pNow: 0.012,
  pBarUpper: 0.02, pBarLower: -0.02, tStartMs: t0, tEndMs: t0 + 3600000, weightMode: "linear",
});

emit({ stEmpty, prEmpty, stBad, stDup, stOnly5153, prOnly5153, stSmallGap, stLargeGap, stHighFill, proxyDonePr, prCounter, hlDeadSt, hlDeadPr, hlCapPosPr, hlCapNegPr, hlCapK0St, svg });
"""
        data = run_js_harness(body, {"tStart": T_START_1H_MS})

        # Empty
        self.assertFalse(data["stEmpty"]["dataSufficient"])
        self.assertEqual(data["stEmpty"]["missingCount"], 59)
        self.assertEqual(data["stEmpty"]["wRem"], 1)
        self.assertIsNone(data["prEmpty"]["fPred"])
        self.assertEqual(data["prEmpty"]["statusLabel"], "数据不足")

        # Strict NaN/null/""/boolean rejection
        self.assertEqual(data["stBad"]["observedCount"], 0)
        self.assertFalse(data["stBad"]["dataSufficient"])
        self.assertEqual(data["stBad"]["missingCount"], 5)

        # Duplicates + unordered
        self.assertEqual(data["stDup"]["observedCount"], 3)
        self.assertEqual(data["stDup"]["duplicateCount"], 1)
        self.assertAlmostEqual(data["stDup"]["pBarPast"], (0.009 + 0.002 + 0.003) / 3.0, places=12)

        # Leading + trailing missing NOT backfilled / NOT future
        self.assertEqual(data["stOnly5153"]["leadingMissingCount"], 50)
        self.assertEqual(data["stOnly5153"]["trailingMissingCount"], 6)
        self.assertEqual(data["stOnly5153"]["filledCount"], 0)
        self.assertEqual(data["stOnly5153"]["wRem"], 1)
        self.assertFalse(data["stOnly5153"]["dataSufficient"])
        self.assertIsNone(data["prOnly5153"]["fPred"])
        self.assertEqual(data["prOnly5153"]["statusLabel"], "数据不足")

        # Small interior gap filled
        self.assertEqual(data["stSmallGap"]["filledCount"], 1)
        self.assertEqual(data["stSmallGap"]["missingCount"], 0)
        self.assertTrue(data["stSmallGap"]["dataSufficient"])

        # Large interior gap (>5) & fill ratio >10% & coverage <80% pause exact prediction
        self.assertFalse(data["stLargeGap"]["dataSufficient"])
        self.assertEqual(data["stLargeGap"]["interiorMissingCount"], 6)
        self.assertFalse(data["stHighFill"]["dataSufficient"])
        self.assertEqual(data["stHighFill"]["filledCount"], 0)
        self.assertEqual(data["stHighFill"]["interiorMissingCount"], 2)

        # Proxy with W_rem=0 MUST NEVER confirm lock or emit awaiting_settlement
        self.assertFalse(data["proxyDonePr"]["isLocked"])
        self.assertFalse(data["proxyDonePr"]["canConfirmLock"])
        self.assertNotEqual(data["proxyDonePr"]["statusCode"], "awaiting_settlement")

        # Counterexample hint: NO "大概率锁定", exact conditional text
        self.assertIsNone(data["prCounter"]["lockLikelyText"])
        self.assertEqual(data["prCounter"]["statusLabel"], "逼近正满")
        self.assertIn("只要不低于", data["prCounter"]["capHintText"])
        self.assertNotIn("大概率", data["prCounter"]["capHintText"])

        # HL deadzone range at 90% elapsed: ±0.45% around midpoint; capped hint avoids double-op; k=0 clears boundOp
        self.assertAlmostEqual(data["hlDeadSt"]["pBarPastLow"], -0.0004, places=12)
        self.assertAlmostEqual(data["hlDeadSt"]["pBarPastHigh"], 0.0006, places=12)
        self.assertAlmostEqual(data["hlDeadPr"]["pCapRange"][1] - data["hlDeadPr"]["pCapRange"][0], 0.009, places=12)
        self.assertEqual(data["hlCapPosPr"]["fPredBoundOp"], ">=")
        self.assertEqual(data["hlCapPosPr"]["pCapBoundOp"], "<=")
        self.assertEqual(data["hlCapNegPr"]["fPredBoundOp"], "<=")
        self.assertEqual(data["hlCapNegPr"]["pCapBoundOp"], ">=")
        self.assertNotIn("不低于 <=", data["hlCapPosPr"]["capHintText"] or "")
        self.assertNotIn("不高于 >=", data["hlCapNegPr"]["floorHintText"] or "")
        self.assertIsNone(data["hlCapK0St"]["pBarPastBoundOp"])

        # SVG uses CSS vars
        self.assertIn("var(--svg-grid)", data["svg"])
        self.assertNotIn("#1b2638", data["svg"])


class TestExchangeAdaptersOffline(unittest.TestCase):
    def test_exchange_order_and_normalize_symbol(self) -> None:
        raw = ["BTC", "btc-usdt-swap", "eth_usdt", "1000PEPEUSDT", "1000000BONK_USDT", "kPEPE", "KAS", "KAT", "KAVA", "  solperp ", "DOGE-USD", ""]
        exp = ["BTC", "BTC", "ETH", "PEPE", "BONK", "PEPE", "KAS", "KAT", "KAVA", "SOL", "DOGE", ""]
        data = run_js_harness("emit({ ids: EXCHANGE_ORDER.map(e => e.id), n: INPUT.raw.map(normalizeBaseSymbol) });", {"raw": raw})
        self.assertEqual(tuple(data["ids"]), EXPECTED_EXCHANGES)
        self.assertEqual(data["n"], exp)

    def test_20_22_23_24_26_native_pagination_fallback_interval_switch_and_delisted(self) -> None:
        """Scenarios 20, 22, 23, 24, 26: OKX/Gate/Bitget native + pagination + non-silent fallback + dynamic interval + HL delisted."""
        body = """
let binanceInterval = 1;
let okxPremiumFail = false;
let gatePremiumFail = false;
let bitgetV3Fail = false;

globalThis.fetch = async (url) => {
  REQUEST_URLS.push(url);

  // Binance (1h initially, then switched to 4h after cache invalidation!)
  if (url === "https://fapi.binance.com/fapi/v1/exchangeInfo") {
    return makeResp({ symbols: [{ symbol: "BTCUSDT", baseAsset: "BTC", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  }
  if (url === "https://fapi.binance.com/fapi/v1/fundingInfo") {
    return makeResp([{ symbol: "BTCUSDT", fundingIntervalHours: binanceInterval, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  }
  if (url.startsWith("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=")) {
    return makeResp({
      nextFundingTime: binanceInterval === 1 ? INPUT.tEnd1h : INPUT.tEnd4h,
      interestRate: "0.0001",
      lastFundingRate: "0.019",
      time: INPUT.now1hMid,
    });
  }
  if (url.startsWith("https://fapi.binance.com/fapi/v1/premiumIndexKlines?")) {
    const start = binanceInterval === 1 ? INPUT.tStart1h : INPUT.tStart4h;
    const rows = [];
    for (let i = 0; i < 30; i++) {
      rows.push([start + i * 60000, "0", "0", "0", "0.002", "0", start + (i + 1) * 60000 - 1]);
    }
    return makeResp(rows);
  }

  // OKX: native premium-history (2 pages, non-exact-minute ts, start<=ts<end) + next_period
  if (url === "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP") {
    return makeResp({
      code: "0",
      data: [{
        instId: "BTC-USDT-SWAP",
        fundingTime: String(INPUT.tEnd4h),
        prevFundingTime: String(INPUT.tStart4h),
        nextFundingTime: String(INPUT.tEnd4h + 4 * 3600000),
        fundingRate: "0.0015",
        minFundingRate: "-0.01",
        maxFundingRate: "0.01",
        interestRate: "0.0001",
        premium: "0.003",
        formulaType: "withRate",
        method: "next_period",
        ts: String(INPUT.tStart4h + 4 * 60000 + 5000),
      }],
    });
  }
  if (url.startsWith("https://www.okx.com/api/v5/public/premium-history?")) {
    if (okxPremiumFail) return makeResp({ code: "50001", msg: "service unavailable", data: [] }, 503);
    if (!url.includes("after=")) {
      return makeResp({
        code: "0",
        data: [
          { ts: String(INPUT.tStart4h + 180000 + 12000), premium: "0.004" },
          { ts: String(INPUT.tStart4h + 120000 + 8000), premium: "0.003" },
        ],
      });
    }
    return makeResp({
      code: "0",
      data: [
        { ts: String(INPUT.tStart4h + 60000 + 5000), premium: "0.002" },
        { ts: String(INPUT.tStart4h + 4000), premium: "0.001" },
      ],
    });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/mark-price-candles?")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.2", "1"]] });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/index-candles?")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.0", "1"]] });
  }
  if (url === "https://www.okx.com/api/v5/public/time") {
    return makeResp({ code: "0", data: [{ ts: String(INPUT.tStart4h + 4 * 60000 + 5000) }] });
  }

  // Gate: native premium_index (seconds, limit=1000, start < ts <= end, YB_USDT zero/positive check)
  if (url === "https://api.gateio.ws/api/v4/futures/usdt/contracts") {
    return makeResp([{ name: "YB_USDT", status: "trading", in_delisting: false }]);
  }
  if (url === "https://api.gateio.ws/api/v4/futures/usdt/contracts/YB_USDT") {
    return makeResp({
      name: "YB_USDT",
      funding_interval: 14400,
      funding_next_apply: INPUT.tEnd4h / 1000,
      funding_rate_limit: "0.02",
      interest_rate: "0.0003",
      mark_price: "99.0",
      index_price: "100.0",
      funding_rate_indicative: "0.00005",
    }, 200, { Date: new Date(INPUT.tStart4h + 4 * 60000 + 5000).toUTCString() });
  }
  if (url.startsWith("https://api.gateio.ws/api/v4/futures/usdt/premium_index?")) {
    if (gatePremiumFail) return makeResp({ message: "down" }, 500);
    // Include tStart (should be EXCLUDED by start < ts <= end) and 4 minutes inside (start, end].
    return makeResp([
      { t: INPUT.tStart4h / 1000, c: "-0.05" },
      { t: (INPUT.tStart4h + 60000) / 1000, c: "0.0001" },
      { t: (INPUT.tStart4h + 120000) / 1000, c: "0.0001" },
      { t: (INPUT.tStart4h + 180000) / 1000, c: "0.0001" },
      { t: (INPUT.tStart4h + 240000) / 1000, c: "0.0001" },
    ]);
  }
  if (url.includes("contract=mark_YB_USDT")) {
    return makeResp([{ t: (INPUT.tStart4h + 60000) / 1000, c: "99" }]);
  }
  if (url.includes("contract=index_YB_USDT")) {
    return makeResp([{ t: (INPUT.tStart4h + 60000) / 1000, c: "100" }]);
  }

  // Bitget: native v3 candles?type=premium + history-candles pagination + fallback to v2 proxy
  if (url === "https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES") {
    return makeResp({ code: "00000", data: [{ symbol: "BTCUSDT", symbolStatus: "normal", quoteCoin: "USDT", fundInterval: "8" }] });
  }
  if (url.startsWith("https://api.bitget.com/api/v2/mix/market/current-fund-rate?")) {
    return makeResp({ code: "00000", requestTime: INPUT.tStart4h + 4 * 60000 + 5000, data: [{ fundingRateInterval: "4", minFundingRate: "-0.02", maxFundingRate: "0.02", nextUpdate: String(INPUT.tEnd4h), fundingRate: "0.0001" }] });
  }
  if (url.startsWith("https://api.bitget.com/api/v2/mix/market/ticker?")) {
    return makeResp({ code: "00000", data: [{ markPrice: "100.1", indexPrice: "100.0", fundingRate: "0.0001" }] });
  }
  if (url.startsWith("https://api.bitget.com/api/v3/market/candles?")) {
    if (bitgetV3Fail) return makeResp({ code: "50000", msg: "v3 error" }, 500);
    return makeResp({ code: "00000", data: [
      [String(INPUT.tStart4h + 120000), "0", "0", "0", "0.003"],
      [String(INPUT.tStart4h + 180000), "0", "0", "0", "0.004"],
    ] });
  }
  if (url.startsWith("https://api.bitget.com/api/v3/market/history-candles?")) {
    return makeResp({ code: "00000", data: [
      [String(INPUT.tStart4h), "0", "0", "0", "0.001"],
      [String(INPUT.tStart4h + 60000), "0", "0", "0", "0.002"],
    ] });
  }
  if (url.includes("history-mark-candles")) {
    return makeResp({ code: "00000", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.2"]] });
  }
  if (url.includes("history-index-candles")) {
    return makeResp({ code: "00000", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.0"]] });
  }

  // Hyperliquid: index-alignment check with delisted MATIC at index 0 and active BTC at index 1
  if (url === "https://api.hyperliquid.xyz/info") {
    return makeResp([
      { universe: [{ name: "MATIC", isDelisted: true }, { name: "BTC" }] },
      [{ funding: "0.0", premium: null }, { funding: "0.0005", premium: "0.004" }],
    ]);
  }
  throw new Error("UNMOCKED: " + url);
};

// Dynamic interval switch via cache invalidation
const bn1 = await fetchExchange("binance", "BTC");
binanceInterval = 4;
invalidateExchangeCache("binance");
const bn4 = await fetchExchange("binance", "BTC");

// OKX native paginated + next_period past tEndMs MUST NOT falsely settle locked prior node
const okxNative = await fetchExchange("okx", "BTC");
okxPremiumFail = true;
const okxDegraded = await fetchExchange("okx", "BTC");
okxPremiumFail = false;

// In-flight cache invalidation test: invalidateExchangeCache mid-flight prevents stale write
let resolveOldEi;
let eiCalls = 0;
const origFetch = globalThis.fetch;
globalThis.fetch = async (url) => {
  if (url === "https://fapi.binance.com/fapi/v1/exchangeInfo") {
    eiCalls += 1;
    if (eiCalls === 1) {
      return new Promise((r) => { resolveOldEi = () => r(makeResp({ symbols: [{ symbol: "OLDUSDT", baseAsset: "OLD", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] })); });
    }
    return makeResp({ symbols: [{ symbol: "NEWUSDT", baseAsset: "NEW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  }
  return origFetch(url);
};
invalidateExchangeCache("binance");
const pOld = fetchExchange("binance", "NEW");
invalidateExchangeCache("binance");
const bnNewAfterInvalidate = await fetchExchange("binance", "NEW");
resolveOldEi();
await pOld;
const bnAfterLateResolve = await fetchExchange("binance", "NEW");
globalThis.fetch = origFetch;

// Gate native + YB interest_rate/3 + limit=1000 + non-silent fallback
const gateNative = await fetchExchange("gate", "YB");
gatePremiumFail = true;
const gateDegraded = await fetchExchange("gate", "YB");

// Bitget v3 native paginated + non-silent fallback
const bgNative = await fetchExchange("bitget", "BTC");
bitgetV3Fail = true;
const bgDegraded = await fetchExchange("bitget", "BTC");

// HL delisted MATIC filtered, BTC aligned by ORIGINAL index 1
const hlMatic = await fetchExchange("hyperliquid", "MATIC");
const hlBtc = await fetchExchange("hyperliquid", "BTC");

emit({ bn1, bn4, bnNewAfterInvalidate, bnAfterLateResolve, okxNative, okxDegraded, gateNative, gateDegraded, bgNative, bgDegraded, hlMatic, hlBtc, urls: REQUEST_URLS });
"""
        data = run_js_harness(body, {
            "tStart1h": T_START_1H_MS,
            "tEnd1h": T_END_1H_MS,
            "tStart4h": T_START_4H_MS,
            "tEnd4h": T_END_4H_MS,
            "now1hMid": T_START_1H_MS + 30 * 60000 + 5000,
        })

        # 22. Dynamic interval switching & in-flight cache invalidation
        self.assertEqual(data["bn1"]["intervalHours"], 1)
        self.assertEqual(data["bn1"]["weightMode"], "equal")
        self.assertEqual(data["bn4"]["intervalHours"], 4)
        self.assertEqual(data["bn4"]["weightMode"], "linear")
        self.assertEqual(data["bnNewAfterInvalidate"]["status"], "ok")
        self.assertEqual(data["bnNewAfterInvalidate"]["contract"], "NEWUSDT")
        self.assertEqual(data["bnAfterLateResolve"]["contract"], "NEWUSDT")

        # 20 & 23. OKX native paginated & non-silent fallback
        self.assertEqual(data["okxNative"]["dataSource"], "okx_premium_history")
        self.assertFalse(data["okxNative"]["isDegraded"])
        self.assertEqual(data["okxNative"]["twap"]["observedCount"], 4)
        self.assertTrue(data["okxNative"]["flags"]["okxNextPeriod"])
        self.assertAlmostEqual(data["okxNative"]["lockedPeriod"]["fundingRate"], 0.0015, places=12)
        self.assertTrue(any("premium-history?" in u and "after=" in u for u in data["urls"]))
        self.assertTrue(data["okxDegraded"]["isDegraded"])
        self.assertTrue(data["okxDegraded"]["isProxy"])
        self.assertIn("降级", data["okxDegraded"]["notes"][0])

        # 24. Gate native (limit=1000, start < ts <= end, interest_rate/3 -> YB +0.005%!)
        self.assertEqual(data["gateNative"]["dataSource"], "gate_premium_index_1m")
        self.assertTrue(any("premium_index?" in u and "limit=1000" in u for u in data["urls"]))
        self.assertEqual(data["gateNative"]["twap"]["observedCount"], 4)
        # tStart (-0.05) MUST be excluded; all 4 in (start, end] equal +0.0001 -> F = +0.005000%
        self.assertAlmostEqual(data["gateNative"]["twap"]["pBarPast"], 0.0001, places=12)
        self.assertAlmostEqual(independent_rate(data["gateNative"]["twap"]["pBarPast"], 4, data["gateNative"]["interest8h"], -0.02, 0.02), 0.00005, places=12)
        self.assertTrue(data["gateDegraded"]["isDegraded"])
        self.assertTrue(data["gateDegraded"]["isProxy"])

        # Bitget v3 native paginated & non-silent fallback
        self.assertEqual(data["bgNative"]["dataSource"], "bitget_v3_premium_candles_1m")
        self.assertFalse(data["bgNative"]["isDegraded"])
        self.assertEqual(data["bgNative"]["twap"]["observedCount"], 4)
        self.assertTrue(any("v3/market/history-candles" in u for u in data["urls"]))
        self.assertTrue(data["bgDegraded"]["isDegraded"])
        self.assertTrue(data["bgDegraded"]["isProxy"])

        # 26. Hyperliquid delisted MATIC filtered, BTC keeps original index 1 context
        self.assertEqual(data["hlMatic"]["status"], "unlisted")
        self.assertTrue(data["hlMatic"]["flags"]["delisted"])
        self.assertEqual(data["hlBtc"]["status"], "ok")
        self.assertAlmostEqual(data["hlBtc"]["displayFundingRate"], 0.0005, places=12)


    def test_okx_next_period_past_tend_does_not_false_settle(self) -> None:
        """MEDIUM #1 regression: next_period must not match prior locked node in funding-rate-history as settled."""
        body = """
globalThis.fetch = async (url) => {
  REQUEST_URLS.push(url);
  if (url === "https://www.okx.com/api/v5/public/time") {
    return makeResp({ code: "0", data: [{ ts: String(INPUT.tEnd4h + 5000) }] });
  }
  if (url.includes("/public/funding-rate?instId=BTC-USDT-SWAP")) {
    return makeResp({
      code: "0",
      data: [{
        instId: "BTC-USDT-SWAP",
        fundingTime: String(INPUT.tEnd4h),
        prevFundingTime: String(INPUT.tStart4h),
        nextFundingTime: String(INPUT.tEnd4h + 4 * 3600000),
        fundingRate: "0.0015",
        minFundingRate: "-0.01",
        maxFundingRate: "0.01",
        interestRate: "0.0001",
        premium: "0.003",
        formulaType: "withRate",
        method: "next_period",
        settState: "settled",
        settFundingRate: "0.0015",
        ts: String(INPUT.tEnd4h + 5000),
      }],
    });
  }
  if (url.includes("/public/premium-history?")) {
    return makeResp({ code: "0", data: [{ ts: String(INPUT.tStart4h + 1000), premium: "0.003" }] });
  }
  if (url.includes("/public/funding-rate-history?")) {
    return makeResp({ code: "0", data: [{ fundingTime: String(INPUT.tEnd4h), realizedRate: "0.0015" }] });
  }
  throw new Error("UNEXPECTED: " + url);
};
const res = await fetchExchange("okx", "BTC");
emit({ res, hitHistory: REQUEST_URLS.some(u => u.includes("funding-rate-history")) });
"""
        data = run_js_harness(body, {"tStart4h": T_START_4H_MS, "tEnd4h": T_END_4H_MS})
        self.assertFalse(data["res"]["isSettled"])
        self.assertTrue(data["res"]["isExpired"])
        self.assertFalse(data["hitHistory"])


class TestAppInitialStateScenarioAndExpiry(unittest.TestCase):
    def test_kpi_summary_counts_awaiting_settlement_and_excludes_proxy_and_hl(self) -> None:
        """LOW #1 regression: awaiting_settlement capped counts; degraded proxy & HL Tier 3 excluded."""
        actions = f"""
const tEnd = {FIXED_NOW_MS} + 60000;
const tStart1h = tEnd - 3600000;
globalThis.fetch = async (url) => {{
  const mk = (body, ok = true, status = 200) => ({{ ok, status, headers: {{ get() {{ return null; }} }}, async json() {{ return body; }} }});
  // Binance: 1h capped awaiting settlement? Use 60 closed bars with nowMs = tEnd (just closed, no settled record yet).
  if (url === "https://fapi.binance.com/fapi/v1/exchangeInfo") return mk({{ symbols: [{{ symbol: "CAPUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }}] }});
  if (url === "https://fapi.binance.com/fapi/v1/fundingInfo") return mk([{{ symbol: "CAPUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }}]);
  if (url === "https://fapi.binance.com/fapi/v1/time") return mk({{ serverTime: tEnd + 1000 }});
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndex?")) return mk({{ nextFundingTime: tEnd, interestRate: "0.0001", lastFundingRate: "0.02", time: tEnd + 1000 }});
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndexKlines?")) {{
    const rows = Array.from({{ length: 60 }}, (_, i) => [tStart1h + i * 60000, "0", "0", "0", "0.20", "0", tStart1h + (i + 1) * 60000 - 1]);
    return mk(rows);
  }}
  if (url.includes("fapi.binance.com/fapi/v1/fundingRate?")) return mk([]);
  // Gate: premium_index fails -> degraded Mark-Index proxy (capped, MUST be excluded from kpiCapped!)
  if (url === "https://api.gateio.ws/api/v4/futures/usdt/contracts") return mk([{{ name: "CAP_USDT", status: "trading", in_delisting: false }}]);
  if (url.includes("contracts/CAP_USDT")) return mk({{ funding_interval: 3600, funding_next_apply: tEnd / 1000, funding_rate_limit: "0.02", interest_rate: "0.0003", mark_price: "120", index_price: "100" }});
  if (url.includes("premium_index?")) return mk({{ message: "down" }}, false, 500);
  if (url.includes("contract=mark_CAP_USDT")) return mk(Array.from({{ length: 60 }}, (_, i) => ({{ t: (tStart1h + i * 60000) / 1000, c: "120" }})));
  if (url.includes("contract=index_CAP_USDT")) return mk(Array.from({{ length: 60 }}, (_, i) => ({{ t: (tStart1h + i * 60000) / 1000, c: "100" }})));
  // Hyperliquid: Tier 3 reverse-solve (normal funding, MUST still be excluded from deterministic kpiCapped!)
  if (url === "https://api.hyperliquid.xyz/info") return mk([{{ universe: [{{ name: "CAP" }}] }}, [{{ funding: "0.005", premium: "0.06" }}]]);
  return mk({{}}, false, 404);
}};
getEl("symbol-input").value = "CAP";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
globalThis.__extra = {{
  kpiCapped: getEl("kpi-capped").textContent,
  kpiCappedSub: getEl("kpi-capped-sub").textContent,
  bodyText: getEl("matrix-body").children.map(r => r.textContent).join("\\n"),
}};
"""
        data = run_app_scenario("", actions)
        # Binance 1h is awaiting_settlement (all 60 closed, +1s past tEnd) -> counted as 正满 1!
        # Gate proxy & Hyperliquid Tier 3 MUST be excluded from deterministic kpiCapped!
        self.assertIn("采样完成，等待结算", data["extra"]["bodyText"])
        self.assertIn("已降级·代理估算", data["extra"]["bodyText"])
        self.assertEqual(data["extra"]["kpiCapped"], "1")
        self.assertIn("正满 1", data["extra"]["kpiCappedSub"])
        self.assertIn("不含 2 所", data["extra"]["kpiCappedSub"])

    def test_empty_and_blank_url_starts_unselected_without_requests(self) -> None:
        for search in ("", "?symbol=", "?symbol=%20%20", "?foo=bar"):
            with self.subTest(search=search):
                data = run_app_scenario(search)
                self.assertEqual(data["fetchUrls"], [])
                self.assertEqual(data["replaceCalls"], [])
                self.assertEqual(data["inputValue"], "")
                self.assertEqual(data["kpiSymbol"], "—")
                self.assertEqual(data["rowClasses"], ["empty-state-row"])
                self.assertIn("暂未选择币种", data["bodyText"])

    def test_27_28_scenario_okx_next_period_isolation_and_expiry_rollover(self) -> None:
        """Scenarios 27 & 28: slider does NOT mutate OKX next_period locked rate; countdown expiry invalidates cache & re-fetches even with autoRefresh OFF."""
        actions = f"""
let phase = 1;
const tEndShort = {FIXED_NOW_MS} + 120000;
const tStartShort = tEndShort - 4 * 3600000;
const tEndNext = tEndShort + 4 * 3600000;
const tStartNext = tEndShort;

globalThis.fetch = async (url) => {{
  FETCH_URLS.push(String(url));
  if (url.includes("okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP")) {{
    return {{
      ok: true, status: 200, headers: {{ get() {{ return null; }} }},
      async json() {{
        return {{
          code: "0",
          data: [{{
            instId: "BTC-USDT-SWAP",
            fundingTime: String(phase === 1 ? tEndShort : tEndNext),
            prevFundingTime: String(phase === 1 ? tStartShort : tStartNext),
            nextFundingTime: String((phase === 1 ? tEndShort : tEndNext) + 4 * 3600000),
            fundingRate: "0.0015",
            minFundingRate: "-0.01",
            maxFundingRate: "0.01",
            interestRate: "0.0001",
            premium: "0.002",
            formulaType: "withRate",
            method: "next_period",
            ts: String(Date.now()),
          }}],
        }};
      }},
    }};
  }}
  if (url.includes("okx.com/api/v5/public/premium-history?")) {{
    const s = phase === 1 ? tStartShort : tStartNext;
    const rows = phase === 1
      ? Array.from({{ length: 238 }}, (_, idx) => ({{ ts: String(s + idx * 60000 + 1000), premium: "0.002" }}))
      : [{{ ts: String(s + 1000), premium: "0.002" }}];
    return {{
      ok: true, status: 200, headers: {{ get() {{ return null; }} }},
      async json() {{
        return {{ code: "0", data: rows }};
      }},
    }};
  }}
  return {{ ok: false, status: 404, headers: {{ get() {{ return null; }} }}, async json() {{ return {{}}; }} }};
}};

const btcChip = getEl("hot-chips").children.find((c) => c.textContent === "BTC");
btcChip.dispatch("click");
for (let i = 0; i < 16; i++) await tick();

// 27. Apply extreme scenario slider +8% -> OKX locked rate text must stay +0.1500%!
const slider = getEl("scenario-slider");
slider.value = "8";
slider.dispatch("input");
await tick();
const simulatedText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");
getEl("scenario-reset").dispatch("click");
await tick();
const resetText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");

// 28. Advance clock past tEndShort with autoRefresh OFF -> tickCountdown shows 已过期, then retries with backoff!
const beforeExpiryCount = FETCH_URLS.filter(u => u.includes("okx.com/api/v5/public/funding-rate")).length;
// First rollover call still lags (phase=1) so row MUST stay 已过期 and suppress retries until 5s backoff elapses.
Date.now = () => tEndShort + 2000;
for (const iv of INTERVALS) {{
  if (iv.ms === 1000) iv.fn();
}}
for (let i = 0; i < 16; i++) await tick();
const expiredText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");
const afterAttempt1Count = FETCH_URLS.filter(u => u.includes("okx.com/api/v5/public/funding-rate")).length;

// Intermediate tick at +3s (only 1s after attempt #1, before 5s backoff) MUST NOT re-fetch!
Date.now = () => tEndShort + 3000;
for (const iv of INTERVALS) {{
  if (iv.ms === 1000) iv.fn();
}}
for (let i = 0; i < 16; i++) await tick();
const afterBackoffCheckCount = FETCH_URLS.filter(u => u.includes("okx.com/api/v5/public/funding-rate")).length;

// 6s later (past 5s backoff) exchange rolls to phase 2 -> recovers!
phase = 2;
Date.now = () => tEndShort + 8000;
for (const iv of INTERVALS) {{
  if (iv.ms === 1000) iv.fn();
}}
for (let i = 0; i < 16; i++) await tick();
const afterExpiryCount = FETCH_URLS.filter(u => u.includes("okx.com/api/v5/public/funding-rate")).length;
const recoveredText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");

// KPI deterministic summary excludes proxy/degraded/HL rows
const kpiCappedSub = getEl("kpi-capped-sub").textContent;

globalThis.__extra = {{ simulatedText, resetText, expiredText, recoveredText, beforeExpiryCount, afterAttempt1Count, afterBackoffCheckCount, afterExpiryCount, kpiCappedSub }};
"""
        data = run_app_scenario("", actions)
        self.assertIn("已锁定节点 +0.1500%", data["extra"]["simulatedText"])
        self.assertIn("下下节点推演", data["extra"]["simulatedText"])
        self.assertIn("下下节点 ", data["extra"]["resetText"])
        self.assertIn("已过期", data["extra"]["expiredText"])
        self.assertNotIn("已结算", data["extra"]["expiredText"])
        self.assertEqual(data["extra"]["afterAttempt1Count"], data["extra"]["beforeExpiryCount"] + 1)
        self.assertEqual(data["extra"]["afterBackoffCheckCount"], data["extra"]["afterAttempt1Count"])
        self.assertEqual(data["extra"]["afterExpiryCount"], data["extra"]["afterAttempt1Count"] + 1)
        self.assertIn("下下节点 ", data["extra"]["recoveredText"])

    def test_settlement_grace_throttles_retries_and_degraded_fill_expires(self) -> None:
        """Round 2 MEDIUM #1 & LOW #1 regression: no 1Hz retry loop during 60s grace; filledCount>0 does not enter grace."""
        actions = f"""
const tEnd = {FIXED_NOW_MS} + 60000;
const tStart1h = tEnd - 3600000;
let piCalls = 0;
let eiCalls = 0;
let gateFilled = false;

globalThis.fetch = async (url) => {{
  const mk = (body, ok = true, status = 200) => ({{ ok, status, headers: {{ get() {{ return null; }} }}, async json() {{ return body; }} }});
  if (url === "https://fapi.binance.com/fapi/v1/exchangeInfo") {{
    eiCalls += 1;
    return mk({{ symbols: [{{ symbol: "GRACEUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }}] }});
  }}
  if (url === "https://fapi.binance.com/fapi/v1/fundingInfo") {{
    return mk([{{ symbol: "GRACEUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }}]);
  }}
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndex?")) {{
    piCalls += 1;
    return mk({{ nextFundingTime: tEnd, interestRate: "0.0001", lastFundingRate: "0.02", time: Date.now() }});
  }}
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndexKlines?")) {{
    const rows = [];
    for (let i = 0; i < 60; i++) {{
      if (gateFilled && i === 10) continue; // interior 1-bar gap -> filledCount=1 -> dataDegraded=true
      rows.push([tStart1h + i * 60000, "0", "0", "0", "0.20", "0", tStart1h + (i + 1) * 60000 - 1]);
    }}
    return mk(rows);
  }}
  if (url.includes("fapi.binance.com/fapi/v1/fundingRate?")) return mk([]);
  return mk({{}}, false, 404);
}};

// Initial query at tEnd + 1s (inside 60s grace, all 60 bars closed, no settled record yet)
Date.now = () => tEnd + 1000;
getEl("symbol-input").value = "GRACE";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
const initPi = piCalls, initEi = eiCalls;
const graceText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");

// Tick 4 consecutive seconds (tEnd+1s..tEnd+4s): MUST trigger at most 1 retry (NOT 4!)
for (const dt of [1000, 2000, 3000, 4000]) {{
  Date.now = () => tEnd + dt;
  for (const iv of INTERVALS) if (iv.ms === 1000) iv.fn();
  for (let i = 0; i < 16; i++) await tick();
}}
const afterGraceTicksPi = piCalls;
const afterGraceTicksEi = eiCalls;

// Now query a filledCount=1 series (dataDegraded=true) at tEnd + 1s -> MUST NOT stay in grace (should mark 已过期!)
gateFilled = true;
getEl("symbol-input").value = "GRACE";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
const degradedText = getEl("matrix-body").children.map(r => r.textContent).join("\\n");

globalThis.__extra = {{ initPi, initEi, afterGraceTicksPi, afterGraceTicksEi, graceText, degradedText }};
"""
        data = run_app_scenario("", actions)
        self.assertIn("采样完成，等待结算", data["extra"]["graceText"])
        self.assertEqual(data["extra"]["afterGraceTicksPi"], data["extra"]["initPi"] + 1)
        self.assertEqual(data["extra"]["afterGraceTicksEi"], data["extra"]["initEi"] + 1)
        self.assertIn("已过期", data["extra"]["degradedText"])
        self.assertNotIn("采样完成，等待结算", data["extra"]["degradedText"])


class TestRound2RegressionSuite(unittest.TestCase):
    """Explicit assertions covering all 15 Round 2 requirements."""

    def test_r2_01_02_03_04_15_rollover_settled_503_backoff_kpi_and_interval_switch(self) -> None:
        """Items 1, 2, 3, 4, 15: settled rollover, HTTP 503 recovery, backoff+low-freq recovery, KPI exclusion, 4h->1h & 1h->4h cache invalidation."""
        # 1 + 4: settled previous -2% returned at +1s -> excluded from KPI immediately, still rolls at +7s to 0%
        act_settled = """
const tEnd = 1797854400000;
let now = tEnd - 55000;
Date.now = () => now;
let calls = 0, fiCalls = 0;
globalThis.fetch = async (url) => {
  const mk = (d, ok = true, status = 200) => ({ ok, status, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("binance.com")) return mk({}, false, 404);
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", baseAsset: "BTW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) { fiCalls++; return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]); }
  const next = now < tEnd + 5000 ? tEnd : tEnd + 3600000;
  if (url.includes("premiumIndex?")) { calls++; return mk({ symbol: "BTWUSDT", interestRate: "0.0001", time: now, nextFundingTime: next }); }
  if (url.includes("premiumIndexKlines?")) {
    const rows = [];
    for (let i = 0; i < 60; i++) {
      const t = next - 3600000 + i * 60000;
      if (t > now) break;
      rows.push([t, "0", "0", "0", next === tEnd ? "-0.18" : "0.0", "0", t + 59999]);
    }
    return mk(rows);
  }
  if (url.includes("fundingRate?")) return mk([{ fundingTime: tEnd + 1, fundingRate: "-0.02" }]);
  return mk({}, false, 404);
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 30; z++) await tick();
const snaps = [];
for (const dt of [-55000, 1000, 3000, 7000, 20000]) {
  now = tEnd + dt;
  if (dt > 0) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let z = 0; z < 30; z++) await tick();
  snaps.push({
    dt, calls, fiCalls,
    kpi: getEl("kpi-capped").textContent,
    kpiSub: getEl("kpi-capped-sub").textContent,
    soonest: getEl("kpi-soonest").textContent,
    row: getEl("matrix-body").children[0].textContent,
  });
}
globalThis.__extra = snaps;
"""
        s_out = run_app_scenario("", act_settled)["extra"]
        self.assertEqual(s_out[0]["kpi"], "1")
        self.assertEqual(s_out[1]["kpi"], "0")  # settled -2% MUST NOT count in current KPI
        self.assertIn("不含 1 所上期已结", s_out[1]["kpiSub"])
        self.assertIn("已结算", s_out[1]["row"])
        self.assertIn("历史已结·待换期", s_out[1]["row"])
        self.assertIn("最近结算 —", s_out[1]["soonest"])
        self.assertEqual(s_out[2]["calls"], s_out[1]["calls"])  # throttled inside 5s backoff
        self.assertEqual(s_out[3]["calls"], 3)  # recovered at +7s
        self.assertGreater(s_out[3]["fiCalls"], s_out[0]["fiCalls"])  # cache invalidated!
        self.assertIn("预测 +0.0013%", s_out[3]["row"])
        self.assertIn("上期实结 -2.0000%", s_out[3]["row"])
        self.assertEqual(s_out[4]["calls"], 3)  # stopped retrying after rollover completed

        # 2 + 3: HTTP 503 recovery, full backoff 0/5/10/20/30/60s, exhausted label, low-freq 60s recovery
        act_backoff = """
const tEnd = 1797854400000;
let now = tEnd - 55000;
Date.now = () => now;
let calls = 0, recover = false;
globalThis.fetch = async (url) => {
  const mk = (d, ok = true, status = 200) => ({ ok, status, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("binance.com")) return mk({}, false, 404);
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", baseAsset: "BTW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  if (url.includes("premiumIndex?")) {
    calls++;
    if (calls >= 2 && !recover) return mk({}, false, 503);
    const next = recover ? tEnd + 3600000 : tEnd;
    return mk({ symbol: "BTWUSDT", interestRate: "0.0001", time: now, nextFundingTime: next });
  }
  if (url.includes("premiumIndexKlines?")) {
    const next = recover ? tEnd + 3600000 : tEnd;
    const count = recover ? 4 : 59;
    const rows = Array.from({ length: count }, (_, i) => [next - 3600000 + i * 60000, "0", "0", "0", recover ? "0.0" : "-0.18", "0", next - 3600000 + (i + 1) * 60000 - 1]);
    return mk(rows);
  }
  if (url.includes("fundingRate?")) return mk([]);
  return mk({}, false, 404);
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 30; z++) await tick();
const trace = [];
// Exact cumulative offsets for delays [0, 5, 10, 20, 30, 60] starting at +1s:
// 1(+0)->call 2, 5(no), 6(+5)->call 3, 15(no), 16(+10)->call 4, 35(no), 36(+20)->call 5, 65(no), 66(+30)->call 6, 125(no), 126(+60)->call 7(exhausted), 186(+60 low-freq)->recover call 8!
for (const dt of [1000, 5000, 6000, 15000, 16000, 35000, 36000, 65000, 66000, 125000, 126000, 185000, 186000]) {
  if (dt === 186000) recover = true;
  now = tEnd + dt;
  for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let z = 0; z < 30; z++) await tick();
  trace.push({ dt, calls, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        b_out = {x["dt"]: x for x in run_app_scenario("", act_backoff)["extra"]}
        self.assertEqual(b_out[1000]["calls"], 2)
        self.assertEqual(b_out[1000]["kpi"], "0")
        self.assertEqual(b_out[5000]["calls"], 2)
        self.assertEqual(b_out[6000]["calls"], 3)
        self.assertEqual(b_out[15000]["calls"], 3)
        self.assertEqual(b_out[16000]["calls"], 4)
        self.assertEqual(b_out[35000]["calls"], 4)
        self.assertEqual(b_out[36000]["calls"], 5)
        self.assertEqual(b_out[65000]["calls"], 5)
        self.assertEqual(b_out[66000]["calls"], 6)
        self.assertEqual(b_out[125000]["calls"], 6)
        self.assertEqual(b_out[126000]["calls"], 7)
        self.assertIn("下一周期数据暂不可用", b_out[126000]["row"])
        self.assertEqual(b_out[185000]["calls"], 7)
        self.assertEqual(b_out[186000]["calls"], 8)  # low-freq 60s recovery succeeded!
        self.assertIn("预测 +0.0013%", b_out[186000]["row"])

        # 15: dynamic interval rollover 4h -> 1h and 1h -> 4h with cap/floor/interest refresh
        act_iv = """
const tEnd = 1797854400000;
let now = tEnd - 55000;
Date.now = () => now;
let phase = 1; // 1: 4h ±2%, 2: 1h ±1% i=0.0, 3: 4h ±3% i=0.0002
const nextOf = () => phase === 1 ? tEnd : (phase === 2 ? tEnd + 3600000 : tEnd + 5 * 3600000);
const ivOf = () => phase === 2 ? 1 : 4;
const capOf = () => phase === 1 ? "0.02" : (phase === 2 ? "0.01" : "0.03");
const i8Of = () => phase === 1 ? "0.0001" : (phase === 2 ? "0.0" : "0.0002");
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "SWUSDT", baseAsset: "SW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "SWUSDT", fundingIntervalHours: ivOf(), adjustedFundingRateCap: capOf(), adjustedFundingRateFloor: "-" + capOf() }]);
  if (url.includes("premiumIndex?")) return mk({ symbol: "SWUSDT", interestRate: i8Of(), time: now, nextFundingTime: nextOf() });
  if (url.includes("premiumIndexKlines?")) {
    const next = nextOf(), iv = ivOf(), start = next - iv * 3600000;
    return mk([[start, "0", "0", "0", "0.0", "0", start + 59999]]);
  }
  return mk([]);
};
getEl("symbol-input").value = "SW";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 30; z++) await tick();
getEl("matrix-body").children[0].dispatch("click");
await tick();
const r1 = getEl("matrix-body").children.map(c => c.textContent).join("\\n");
phase = 2; now = tEnd + 2000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let z = 0; z < 30; z++) await tick();
const r2 = getEl("matrix-body").children.map(c => c.textContent).join("\\n");
phase = 3; now = tEnd + 3600000 + 2000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let z = 0; z < 30; z++) await tick();
const r3 = getEl("matrix-body").children.map(c => c.textContent).join("\\n");
globalThis.__extra = { r1, r2, r3 };
"""
        iv_out = run_app_scenario("", act_iv)["extra"]
        self.assertIn("4h · ", iv_out["r1"])
        self.assertIn("TWAP", iv_out["r1"])
        self.assertIn("+2.000%", iv_out["r1"])
        self.assertIn("基准利率 I_8h+0.0100%", iv_out["r1"])
        self.assertIn("1h · ", iv_out["r2"])
        self.assertIn("SMA", iv_out["r2"])
        self.assertIn("+1.000%", iv_out["r2"])
        self.assertIn("基准利率 I_8h0.0000%", iv_out["r2"])
        self.assertIn("4h · ", iv_out["r3"])
        self.assertIn("TWAP", iv_out["r3"])
        self.assertIn("+3.000%", iv_out["r3"])
        self.assertIn("基准利率 I_8h+0.0200%", iv_out["r3"])

    def test_r2_05_06_13_gate_fallback_params_and_window_semantics(self) -> None:
        """Items 5, 6, 13: Gate fallback forbids limit with from/to, uses start<=ts<end & ts+60s<=now; native keeps start<ts<=end & limit=1000."""
        body = """
const start = 1798610400000;
const end = start + 3600000;
const now = start + 59 * 60000 + 5000;
Date.now = () => now;
const gtMeta = { name: "BTC_USDT", status: "trading", in_delisting: false, funding_interval: 3600, funding_next_apply: end / 1000, funding_rate_limit: "0.02", interest_rate: "0.0003" };
const nativeUrls = [], proxyUrls = [];
let mode = "native";
globalThis.fetch = async (url) => {
  if (mode === "native") nativeUrls.push(url); else proxyUrls.push(url);
  if (url.endsWith("/contracts")) return makeResp([gtMeta]);
  if (url.endsWith("/BTC_USDT")) return makeResp(gtMeta, 200, { Date: new Date(now).toUTCString() });
  if (url.includes("/premium_index?")) {
    if (mode === "proxy") return makeResp({ message: "unavailable" }, 503);
    // Include tStart (must be excluded by end_inclusive) + 59 bars in (start, end - 60s] + bar at end (must be excluded by now)
    return makeResp(Array.from({ length: 60 }, (_, i) => ({ t: start / 1000 + i * 60, c: i === 0 ? "-0.5" : "0.001" })));
  }
  if (url.includes("/candlesticks?")) {
    if (/[?&]limit=/.test(url) && /[?&]from=/.test(url) && /[?&]to=/.test(url)) {
      return makeResp({ label: "INVALID_PARAM_VALUE", message: "limit and from and to cannot be present at the same time" }, 400);
    }
    const isMark = /[?&]contract=mark_/.test(url);
    return makeResp(Array.from({ length: 60 }, (_, i) => ({
      t: start / 1000 + i * 60,
      c: isMark ? (i === 59 ? "104" : "101") : "100",
    })));
  }
  return makeResp({}, 404);
};
invalidateExchangeCache();
const nat = await fetchExchange("gate", "BTC");
mode = "proxy";
invalidateExchangeCache();
const prx = await fetchExchange("gate", "BTC");
emit({ nat, prx, nativeUrls, proxyUrls });
"""
        d = run_js_harness(body)
        # Native: keeps limit=1000 and excludes t=start (-0.5)
        self.assertTrue(any("premium_index?" in u and "limit=1000" in u for u in d["nativeUrls"]))
        self.assertEqual(d["nat"]["windowMode"], "end_inclusive")
        self.assertEqual(d["nat"]["twap"]["observedCount"], 59)
        self.assertAlmostEqual(d["nat"]["twap"]["pBarPast"], 0.001, places=12)
        # Proxy: NO limit= with from/to; keeps slot 1 (t=start) and treats 60th forming bar (c=104 -> 0.04) as provisional!
        candle_urls = [u for u in d["proxyUrls"] if "/candlesticks?" in u]
        self.assertEqual(len(candle_urls), 2)
        for u in candle_urls:
            self.assertIn("from=", u)
            self.assertIn("to=", u)
            self.assertNotIn("limit=", u)
        self.assertEqual(d["prx"]["status"], "ok")
        self.assertTrue(d["prx"]["isDegraded"])
        self.assertTrue(d["prx"]["isProxy"])
        self.assertEqual(d["prx"]["windowMode"], "start_inclusive")
        self.assertEqual(d["prx"]["twap"]["observedCount"], 59)
        self.assertEqual(d["prx"]["twap"]["provisionalCount"], 1)
        self.assertEqual(d["prx"]["twap"]["series"][0]["i"], 1)
        self.assertEqual(d["prx"]["twap"]["series"][0]["ts"], 1798610400000)
        self.assertEqual(d["prx"]["twap"]["series"][-1]["i"], 59)
        self.assertAlmostEqual(d["prx"]["twap"]["series"][-1]["p"], 0.01, places=12)
        self.assertAlmostEqual(d["prx"]["twap"]["provisionalPremium"], 0.04, places=12)

    def test_r2_07_okx_server_clock_separation_and_norate_pause(self) -> None:
        """Item 7: OKX uses /api/v5/public/time RTT midpoint, separates stale fr.ts (5/30/46/90s), handles invalid/high-RTT/error fallback, pauses noRate."""
        body = """
const start = 1798610400000;
const end = start + 3600000;
const baseNow = start + 59 * 60000 + 5000;
const lags = [5000, 30000, 46000, 90000];
const lagResults = [];
for (const lag of lags) {
  let callIdx = 0;
  Date.now = () => baseNow;
  invalidateExchangeCache("okx");
  globalThis.fetch = async (url) => {
    if (url.includes("/public/time")) {
      return makeResp({ code: "0", data: [{ ts: String(baseNow + 500) }] });
    }
    if (url.includes("/public/funding-rate")) {
      return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(baseNow + 500 - lag) }] });
    }
    if (url.includes("/public/premium-history")) {
      return makeResp({ code: "0", data: Array.from({ length: 59 }, (_, i) => ({ ts: String(start + i * 60000 + 1000), premium: "0.001" })) });
    }
    return makeResp({}, 404);
  };
  const r = await fetchExchange("okx", "BTC");
  lagResults.push({ lag, offset: r.clockOffsetMs, source: r.timeSource, quoteLagMs: r.quoteLagMs, observed: r.twap.observedCount, countdownSec: Math.floor((r.tEndMs - (baseNow + r.clockOffsetMs)) / 1000) });
}

// RTT midpoint test: t0=baseNow, t1=baseNow+400 -> mid=baseNow+200; serverTs=baseNow+700 -> offset=+500 (not +700/+300)
let tickToggle = 0;
Date.now = () => {
  // fetchJsonWithMeta calls Date.now() for reqStart, fetchVenueClock calls t0/t1, etc.
  // Use predictable ramp ONLY inside /public/time.
  return baseNow + tickToggle;
};
invalidateExchangeCache("okx");
globalThis.fetch = async (url) => {
  if (url.includes("/public/time")) {
    tickToggle = 0;
    const origNow = Date.now;
    let calls = 0;
    Date.now = () => { calls++; return baseNow + (calls >= 2 ? 400 : 0); };
    const resp = makeResp({ code: "0", data: [{ ts: String(baseNow + 700) }] });
    const origJson = resp.json;
    resp.json = async () => { Date.now = () => baseNow + 400; return origJson(); };
    return resp;
  }
  if (url.includes("/public/funding-rate")) {
    return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(baseNow - 46000) }] });
  }
  if (url.includes("/public/premium-history")) {
    return makeResp({ code: "0", data: [{ ts: String(start + 1000), premium: "0.001" }] });
  }
  return makeResp({}, 404);
};
const rttRes = await fetchExchange("okx", "BTC");

// Invalid timestamp -> fallback to HTTP Date + isolated noRate pause with FULL 59/59 valid bars
const full59 = Array.from({ length: 59 }, (_, i) => ({ ts: String(start + i * 60000 + 1000), premium: "0.001" }));
Date.now = () => baseNow;
invalidateExchangeCache("okx");
globalThis.fetch = async (url) => {
  if (url.includes("/public/time")) return makeResp({ code: "0", data: [{ ts: "bad-ts" }] });
  if (url.includes("/public/funding-rate")) return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "noRate", method: "current_period", ts: String(baseNow - 60000) }] }, 200, { Date: new Date(baseNow + 2000).toUTCString() });
  if (url.includes("/public/premium-history")) return makeResp({ code: "0", data: full59 });
  return makeResp({}, 404);
};
const noRateRes = await fetchExchange("okx", "BTC");
const noRatePred = evaluateMarketPrediction({ ...noRateRes, ...noRateRes.twap });

// High RTT (>10s) -> must NOT trust /public/time midpoint; falls back to HTTP Date from /public/time
Date.now = () => baseNow;
invalidateExchangeCache("okx");
globalThis.fetch = async (url) => {
  if (url.includes("/public/time")) {
    let calls = 0;
    Date.now = () => { calls++; return baseNow + (calls >= 2 ? 12000 : 0); };
    const resp = makeResp({ code: "0", data: [{ ts: String(baseNow + 90000) }] }, 200, { Date: new Date(baseNow + 8000).toUTCString() });
    const origJson = resp.json;
    resp.json = async () => { Date.now = () => baseNow + 12000; return origJson(); };
    return resp;
  }
  if (url.includes("/public/funding-rate")) return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(baseNow) }] });
  if (url.includes("/public/premium-history")) return makeResp({ code: "0", data: full59 });
  return makeResp({}, 404);
};
const highRttRes = await fetchExchange("okx", "BTC");

// /public/time HTTP 503 with funding-rate Date header -> http-date; without Date -> local (offset 0)
Date.now = () => baseNow;
invalidateExchangeCache("okx");
globalThis.fetch = async (url) => {
  if (url.includes("/public/time")) return makeResp({ code: "50001", msg: "down" }, 503);
  if (url.includes("/public/funding-rate")) return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(baseNow - 46000) }] }, 200, { Date: new Date(baseNow + 3000).toUTCString() });
  if (url.includes("/public/premium-history")) return makeResp({ code: "0", data: full59 });
  return makeResp({}, 404);
};
const errDateRes = await fetchExchange("okx", "BTC");

Date.now = () => baseNow;
invalidateExchangeCache("okx");
globalThis.fetch = async (url) => {
  if (url.includes("/public/time")) return makeResp({ code: "50001", msg: "down" }, 503);
  if (url.includes("/public/funding-rate")) return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(baseNow - 46000) }] });
  if (url.includes("/public/premium-history")) return makeResp({ code: "0", data: full59 });
  return makeResp({}, 404);
};
const errLocalRes = await fetchExchange("okx", "BTC");

emit({ lagResults, rttOffset: rttRes.clockOffsetMs, rttSource: rttRes.timeSource, noRateRes, noRatePred, highRttRes, errDateRes, errLocalRes });
"""
        d = run_js_harness(body)
        for row in d["lagResults"]:
            self.assertEqual(row["source"], "exchange-time")
            self.assertEqual(row["offset"], 500)
            self.assertEqual(row["quoteLagMs"], row["lag"])
            self.assertEqual(row["observed"], 59)
            self.assertEqual(row["countdownSec"], 54)  # identical regardless of fr.ts lag!
        self.assertEqual(d["rttSource"], "exchange-time")
        self.assertEqual(d["rttOffset"], 500)
        self.assertEqual(d["noRateRes"]["timeSource"], "http-date")
        self.assertEqual(d["noRateRes"]["twap"]["observedCount"], 59)
        self.assertFalse(d["noRateRes"]["twap"]["dataSufficient"])
        self.assertIn("noRate", d["noRateRes"]["twap"]["pauseReason"])
        self.assertIsNone(d["noRatePred"]["fPred"])
        self.assertEqual(d["noRatePred"]["statusCode"], "insufficient")
        # High-RTT (>10s) must reject midpoint offset and fall back to HTTP Date from /public/time (reqMid=baseNow+6000, Date=baseNow+8000 -> +2000)
        self.assertEqual(d["highRttRes"]["timeSource"], "http-date")
        self.assertEqual(d["highRttRes"]["clockOffsetMs"], 2000)
        # /public/time 503 fallbacks
        self.assertEqual(d["errDateRes"]["timeSource"], "http-date")
        self.assertEqual(d["errDateRes"]["clockOffsetMs"], 3000)
        self.assertEqual(d["errLocalRes"]["timeSource"], "local")
        self.assertEqual(d["errLocalRes"]["clockOffsetMs"], 0)

    def test_r2_08_okx_fallback_six_col_confirm_matrix(self) -> None:
        """Item 8: All 6 confirm cases + malformed/missing confirm row."""
        body = """
const start = 1798610400000;
const end = start + 3600000;
const now = start + 3 * 60000 + 5000;
Date.now = () => now;
const cases = [
  { name: "both_1", mark: [[start, "0", "0", "0", "101", "1"]], idx: [[start, "0", "0", "0", "100", "1"]], expObs: 1, expProv: 0 },
  { name: "mark0_idx1", mark: [[start, "0", "0", "0", "101", "0"]], idx: [[start, "0", "0", "0", "100", "1"]], expObs: 0, expProv: 1 },
  { name: "mark1_idx0", mark: [[start, "0", "0", "0", "101", "1"]], idx: [[start, "0", "0", "0", "100", "0"]], expObs: 0, expProv: 1 },
  { name: "both_0", mark: [[start, "0", "0", "0", "101", "0"]], idx: [[start, "0", "0", "0", "100", "0"]], expObs: 0, expProv: 1 },
  { name: "past_boundary_still_0", mark: [[start, "0", "0", "0", "101", "0"]], idx: [[start, "0", "0", "0", "100", "0"]], expObs: 0, expProv: 1 },
  { name: "mismatched_ts", mark: [[start, "0", "0", "0", "101", "1"]], idx: [[start + 60000, "0", "0", "0", "100", "1"]], expObs: 0, expProv: 0 },
  { name: "missing_confirm_past_close", mark: [[start, "0", "0", "0", "101"]], idx: [[start, "0", "0", "0", "100"]], expObs: 1, expProv: 0 },
  { name: "missing_confirm_unclosed", mark: [[start + 180000, "0", "0", "0", "101"]], idx: [[start + 180000, "0", "0", "0", "100"]], expObs: 0, expProv: 1 },
  { name: "malformed_confirm_abc_past_close", mark: [[start, "0", "0", "0", "101", "abc"]], idx: [[start, "0", "0", "0", "100", "1"]], expObs: 1, expProv: 0 },
  { name: "malformed_confirm_2_unclosed", mark: [[start + 180000, "0", "0", "0", "101", "2"]], idx: [[start + 180000, "0", "0", "0", "100", "1"]], expObs: 0, expProv: 1 },
];
const out = [];
for (const c of cases) {
  invalidateExchangeCache("okx");
  globalThis.fetch = async (url) => {
    if (url.includes("/public/time")) return makeResp({ code: "0", data: [{ ts: String(now) }] });
    if (url.includes("/public/funding-rate")) return makeResp({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(now) }] });
    if (url.includes("/public/premium-history")) return makeResp({ code: "50001", msg: "down" }, 503);
    if (url.includes("mark-price-candles")) return makeResp({ code: "0", data: c.mark.map(r => r.map(String)) });
    if (url.includes("index-candles")) return makeResp({ code: "0", data: c.idx.map(r => r.map(String)) });
    return makeResp({}, 404);
  };
  const r = await fetchExchange("okx", "BTC");
  out.push({ name: c.name, obs: r.twap.observedCount, prov: r.twap.provisionalCount, expObs: c.expObs, expProv: c.expProv, isProxy: r.isProxy });
}
emit(out);
"""
        for row in run_js_harness(body):
            with self.subTest(case=row["name"]):
                self.assertTrue(row["isProxy"])
                self.assertEqual(row["obs"], row["expObs"])
                self.assertEqual(row["prov"], row["expProv"])

    def test_r2_09_10_hyperliquid_cap_and_deadzone_precision(self) -> None:
        """Items 9 & 10: symmetric cap tolerance around ±0.5% and exact deadzone display precision (>=5dp)."""
        body = """
const now = 1798610400000 + 589 * 5000;
const vals = [0.0049990, 0.0049995, 0.0049999, 0.0050000, -0.0049990, -0.0049995, -0.0049999, -0.0050000];
const capChecks = vals.map(f => {
  const st = computeHyperliquidState(f, 0.0, now);
  const roundtrip = computeFundingFromPbar(st.pBarPast, 1, 0.0001, -0.005, 0.005);
  return { f, isCapped: st.isCapped, boundOp: st.pBarPastBoundOp, roundtrip };
});
const dzChecks = [];
for (let t = 0; t <= 14; t++) {
  const p = -0.000347 + t * 1e-7;
  const st = computeHyperliquidState(0.0000125, p, now);
  const pr = evaluateMarketPrediction({ ...st, isHyperliquid: true, hlDeadzone: true });
  dzChecks.push({ p, fPred: pr.fPred, range: pr.fPredRange });
}
emit({ capChecks, dzChecks });
"""
        d = run_js_harness(body)
        for row in d["capChecks"]:
            with self.subTest(f=row["f"]):
                expected_cap = abs(row["f"]) == 0.005
                self.assertEqual(row["isCapped"], expected_cap)
                if not expected_cap:
                    self.assertIsNone(row["boundOp"])
                    self.assertAlmostEqual(row["roundtrip"], row["f"], places=12)
                else:
                    self.assertEqual(row["boundOp"], ">=" if row["f"] > 0 else "<=")
        for row in d["dzChecks"]:
            self.assertEqual(row["fPred"], 0.0000125)
            self.assertEqual(row["range"], [0.0000125, 0.0000125])

        # Verify UI renders HL >=5 decimal places (+0.00125%) without mismatched [0.0012%, 0.0012%]
        hl_ui = f"""
globalThis.fetch = async (url) => {{
  if (url.includes("hyperliquid.xyz/info")) {{
    return {{ ok: true, status: 200, headers: {{ get() {{ return null; }} }}, async json() {{
      return [{{ universe: [{{ name: "BTC" }}] }}, [{{ funding: "0.0000125", premium: "-0.0003469" }}]];
    }} }};
  }}
  return {{ ok: false, status: 404, headers: {{ get() {{ return null; }} }}, async json() {{ return {{}}; }} }};
}};
getEl("symbol-input").value = "BTC";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
const hlRow = getEl("matrix-body").children.find(r => r.dataset?.exchangeId === "hyperliquid");
globalThis.__extra = {{ hlText: hlRow.textContent }};
"""
        hl_text = run_app_scenario("", hl_ui)["extra"]["hlText"]
        self.assertIn("+0.00125%", hl_text)
        self.assertNotIn("[+0.0012%", hl_text)
        self.assertNotIn("[+0.00125%, +0.00125%]", hl_text)

        # Verify flipped boundOp rounding soundness on HL capped (k=300, wRem=420):
        # neg-capped (-0.005): pCap=+9.835714% with >= MUST floor to +9.8357% (real >= displayed)
        # pos-capped (+0.005): pFloor=-9.835714% with <= MUST ceil to -9.8357% (real <= displayed)
        hl_flip_now = 1798610400000 + 300 * 5000
        hl_flip_ui = """
globalThis.fetch = async (url) => {
  if (url.includes("hyperliquid.xyz/info")) {
    return { ok: true, status: 200, headers: { get() { return null; } }, async json() {
      return [{ universe: [{ name: "NEG" }, { name: "POS" }] }, [
        { funding: "-0.005", premium: "-0.06" },
        { funding: "0.005", premium: "0.06" },
      ]];
    } };
  }
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "NEG";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
const negRow = getEl("matrix-body").children.find(r => r.dataset?.exchangeId === "hyperliquid");
negRow.dispatch("click");
await tick();
const negText = getEl("matrix-body").children.filter(r => r.dataset?.exchangeId === "hyperliquid").map(r => r.textContent).join("\\n");
getEl("symbol-input").value = "POS";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 20; i++) await tick();
const posRow = getEl("matrix-body").children.find(r => r.dataset?.exchangeId === "hyperliquid");
posRow.dispatch("click");
await tick();
const posText = getEl("matrix-body").children.filter(r => r.dataset?.exchangeId === "hyperliquid").map(r => r.textContent).join("\\n");
globalThis.__extra = { negText, posText };
"""
        flip = run_app_scenario("", hl_flip_ui, now_ms=hl_flip_now)["extra"]
        self.assertIn("正 >= +9.8357%", flip["negText"])
        self.assertIn("正满临界 P_cap（保守下限）", flip["negText"])
        self.assertIn("负 <= -9.8357%", flip["posText"])
        self.assertIn("负满临界 P_floor（保守上限）", flip["posText"])

    def test_r2_11_critical_premium_conservative_roundtrip_and_svg(self) -> None:
        """Item 11: Conservative displayed critical values ALWAYS trigger cap/floor when plugged back into independent formula, plus nearSettlement=6dp and roundBoundPct containment."""
        driver = f"""
import {{ evaluateMarketPrediction, getCriticalDigits, roundCriticalPct, roundBoundPct }} from "{MATH_JS_URI}";
import {{ renderPremiumSvg }} from "{SVG_JS_URI}";
const checks = [];
for (const near of [false, true]) {{
  for (const N of [1, 2, 4, 8]) {{
    for (const I of [0, 0.0001]) {{
      for (const B of [0.00025, 0.003, 0.02]) {{
        for (const a of [0, 0.5, 0.98]) {{
          for (const p of [-0.1, 0, 0.1]) {{
            const ev = evaluateMarketPrediction({{
              intervalHours: N, interest8h: I, fMin: -B, fMax: B,
              wTot: 1000, wPast: a * 1000, wRem: 1000 * (1 - a), sPast: p * a * 1000, pNow: 0,
            }});
            const dc = getCriticalDigits(ev.pCap, near);
            const df = getCriticalDigits(ev.pFloor, near);
            checks.push({{
              near, N, I, B, a, p, dc, df,
              rc: roundCriticalPct(ev.pCap, "cap", dc) / 100,
              rf: roundCriticalPct(ev.pFloor, "floor", df) / 100,
            }});
          }}
        }}
      }}
    }}
  }}
}}
const svg = renderPremiumSvg({{
  series: [{{ ts: 1798610400000, p: 0.001 }}, {{ ts: 1798610460000, p: 0.002 }}],
  pBarPast: 0.0015, pNow: 0.002, pBarUpper: 0.0405, pBarLower: -0.0405,
  tStartMs: 1798610400000, tEndMs: 1798614000000, mode: "full",
}});
const tinyCap = roundCriticalPct(1e-7, "cap", 4);
const tinyFlr = roundCriticalPct(-1e-7, "floor", 4);
const nearDigits = getCriticalDigits(0.123456, true);
const boundLow = roundBoundPct(-0.00010000000000005, "low", 2) / 100;
const boundHigh = roundBoundPct(0.00010000000000005, "high", 2) / 100;
const out = JSON.stringify({{ checks, svg, tinyCap, tinyFlr, nearDigits, boundLow, boundHigh }});
if (typeof print === "function") print(out); else console.log(out);
"""
        _, d = vf.run_js_module(driver, timeout=20)
        for c in d["checks"]:
            p_bar_cap = (c["p"] * c["a"] * 1000 + 1000 * (1 - c["a"]) * c["rc"]) / 1000
            p_bar_flr = (c["p"] * c["a"] * 1000 + 1000 * (1 - c["a"]) * c["rf"]) / 1000
            self.assertEqual(independent_rate(p_bar_cap, c["N"], c["I"], -c["B"], c["B"]), c["B"])
            self.assertEqual(independent_rate(p_bar_flr, c["N"], c["I"], -c["B"], c["B"]), -c["B"])
        self.assertGreater(d["tinyCap"], 0)
        self.assertLess(d["tinyFlr"], 0)
        self.assertEqual(d["nearDigits"], 6)
        self.assertLessEqual(d["boundLow"], -0.00010000000000005)
        self.assertGreaterEqual(d["boundHigh"], 0.00010000000000005)
        self.assertIn("+4.0500%", d["svg"])
        self.assertIn("-4.0500%", d["svg"])

    def test_r2_12_scenario_labels_kpi_and_thresholds_unchanged(self) -> None:
        """Item 12: Live vs scenario status labels, KPI heading switches to 推演满费率, thresholds invariant, delta distinguished."""
        actions = f"""
const tEnd = {FIXED_NOW_MS} + 1800000;
const tStart = tEnd - 3600000;
globalThis.fetch = async (url) => {{
  const mk = (d) => ({{ ok: true, status: 200, headers: {{ get() {{ return null; }} }}, async json() {{ return d; }} }});
  if (!url.includes("binance.com")) return mk({{}}, false, 404);
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({{ serverTime: {FIXED_NOW_MS} }});
  if (url.includes("exchangeInfo")) return mk({{ symbols: [{{ symbol: "SIMUSDT", baseAsset: "SIM", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }}] }});
  if (url.includes("fundingInfo")) return mk([{{ symbol: "SIMUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }}]);
  if (url.includes("premiumIndex?")) return mk({{ symbol: "SIMUSDT", interestRate: "0.0001", time: {FIXED_NOW_MS}, nextFundingTime: tEnd }});
  if (url.includes("premiumIndexKlines?")) {{
    return mk(Array.from({{ length: 30 }}, (_, i) => [tStart + i * 60000, "0", "0", "0", "0.20", "0", tStart + (i + 1) * 60000 - 1]));
  }}
  return mk([]);
}};
getEl("symbol-input").value = "SIM";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 25; z++) await tick();
const liveLabel = getEl("kpi-capped-label").textContent;
const liveRow = getEl("matrix-body").children[0].textContent;
getEl("scenario-input").value = "20";
getEl("scenario-input").dispatch("input");
await tick();
const simPosLabel = getEl("kpi-capped-label").textContent;
const simPosRow = getEl("matrix-body").children[0].textContent;
getEl("scenario-input").value = "-52.1001";
getEl("scenario-input").dispatch("input");
await tick();
getEl("matrix-body").children[0].dispatch("click");
await tick();
const simNegRow = getEl("matrix-body").children[0].textContent;
const simDrawer = getEl("matrix-body").children[1].textContent;
globalThis.__extra = {{ liveLabel, liveRow, simPosLabel, simPosRow, simNegRow, simDrawer }};
"""
        d = run_app_scenario("", actions)["extra"]
        self.assertEqual(d["liveLabel"], "预计满费率")
        self.assertEqual(d["simPosLabel"], "推演满费率")
        self.assertIn("按当前溢价预计正满", d["liveRow"])
        self.assertIn("按假设溢价预计正满", d["simPosRow"])
        self.assertIn("按假设溢价预计负满", d["simNegRow"])
        self.assertNotIn("按当前溢价预计", d["simPosRow"])
        self.assertNotIn("按当前溢价预计", d["simNegRow"])
        self.assertIn("距假设差", d["simPosRow"])
        # Critical thresholds invariant across live vs simulated modes
        for tok in ("正 ≥ +12.1000%", "负 ≤ -52.1001%"):
            self.assertIn(tok, d["liveRow"])
            self.assertIn(tok, d["simPosRow"])
            self.assertIn(tok, d["simNegRow"])
        # Drawer distinguishes live vs assumed deltas
        self.assertIn("距当前溢价 (正/负)", d["simDrawer"])
        self.assertIn("距假设溢价 (正/负)", d["simDrawer"])

    def test_r2_14_symbol_switch_and_auto_refresh_concurrency(self) -> None:
        """Item 14: Stale rollover fetch after symbol switch, 30s auto-refresh, or manual refresh must NOT pollute or deadlock rollover."""
        actions = """
const tEnd = 1797854400000;
let now = tEnd - 55000;
Date.now = () => now;
let resolveSlowRollover;
let resolveAutoRefresh;
let resolveManualRefresh;
let bnOldCalls = 0;
let bnAutoCalls = 0;
let mode = "switch";
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [
    { symbol: "OLDUSDT", baseAsset: "OLD", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
    { symbol: "NEWUSDT", baseAsset: "NEW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
    { symbol: "AUTUSDT", baseAsset: "AUT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
  ] });
  if (url.includes("fundingInfo")) return mk([
    { symbol: "OLDUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" },
    { symbol: "NEWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" },
    { symbol: "AUTUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" },
  ]);
  if (url.includes("premiumIndex?symbol=OLDUSDT")) {
    bnOldCalls++;
    if (bnOldCalls === 2) {
      return new Promise(r => { resolveSlowRollover = () => r(mk({ symbol: "OLDUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd + 3600000 })); });
    }
    return mk({ symbol: "OLDUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd });
  }
  if (url.includes("premiumIndex?symbol=NEWUSDT")) {
    return mk({ symbol: "NEWUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd + 7200000 });
  }
  if (url.includes("premiumIndex?symbol=AUTUSDT")) {
    bnAutoCalls++;
    if (mode === "auto_stale_rollover") {
      // call 1: initial (tEnd), call 2: slow rollover (stale tEnd, resolved late), call 3: 30s auto-refresh (new tEnd+3600000)
      if (bnAutoCalls === 2) {
        return new Promise(r => { resolveAutoRefresh = () => r(mk({ symbol: "AUTUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd })); });
      }
      if (bnAutoCalls === 3) {
        return new Promise(r => { resolveManualRefresh = () => r(mk({ symbol: "AUTUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd + 3600000 })); });
      }
    }
    return mk({ symbol: "AUTUSDT", interestRate: "0.0001", time: now, nextFundingTime: bnAutoCalls >= 5 ? tEnd + 7200000 : (bnAutoCalls >= 3 ? tEnd + 3600000 : tEnd) });
  }
  if (url.includes("premiumIndexKlines?")) {
    const sym = url.includes("OLDUSDT") ? "OLD" : (url.includes("NEWUSDT") ? "NEW" : "AUT");
    const start = sym === "OLD" ? tEnd - 3600000 : (sym === "NEW" ? tEnd + 3600000 : (bnAutoCalls >= 5 ? tEnd + 3600000 : (bnAutoCalls >= 3 ? tEnd : tEnd - 3600000)));
    return mk(Array.from({ length: sym === "AUT" && bnAutoCalls === 1 ? 59 : 4 }, (_, i) => [start + i * 60000, "0", "0", "0", sym === "OLD" ? "-0.20" : "0.0", "0", start + (i + 1) * 60000 - 1]));
  }
  return mk([]);
};
// Case A: symbol switch OLD -> NEW drops late OLD rollover
getEl("symbol-input").value = "OLD";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 25; z++) await tick();
now = tEnd + 1000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let z = 0; z < 10; z++) await tick();
getEl("symbol-input").value = "NEW";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 25; z++) await tick();
resolveSlowRollover();
for (let z = 0; z < 25; z++) await tick();
const afterSwitchSymbol = getEl("kpi-symbol").textContent;
const afterSwitchRow = getEl("matrix-body").children[0].textContent;

// Case B: 30s auto-refresh during in-flight rollover supersedes rollover without duplicate tick fetch
mode = "auto_stale_rollover";
now = tEnd - 55000;
getEl("symbol-input").value = "AUT";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 25; z++) await tick();
getEl("auto-refresh-toggle").checked = true;
getEl("auto-refresh-toggle").dispatch("change");
now = tEnd + 1000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn(); // starts slow rollover call #2
for (let z = 0; z < 10; z++) await tick();
const callsBeforeAuto = bnAutoCalls;
for (const it of INTERVALS) if (it.ms === 30000) it.fn(); // 30s auto-refresh starts call #3
for (let z = 0; z < 10; z++) await tick();
const callsDuringAuto = bnAutoCalls;
// Tick past 5s backoff WHILE auto-refresh call #3 is still in flight -> MUST NOT spawn duplicate call #4!
now = tEnd + 7000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let z = 0; z < 10; z++) await tick();
const callsAfterTickDuringAuto = bnAutoCalls;
// Finish auto-refresh call #3 (new period tEnd+3600000), THEN finish stale rollover call #2 (old tEnd)
resolveManualRefresh();
for (let z = 0; z < 25; z++) await tick();
resolveAutoRefresh();
for (let z = 0; z < 25; z++) await tick();
const afterAutoRow = getEl("matrix-body").children[0].textContent;

// Case C: manual refresh during active rollover (tEnd+3600000 expired -> call #4 returns old tEnd+3600000, then next tick call #5 rolls to tEnd+7200000)
now = tEnd + 3600000 + 1000;
getEl("refresh-btn").dispatch("click"); // call #4 (monotonic: stays at tEnd+3600000, never regresses)
for (let z = 0; z < 25; z++) await tick();
now = tEnd + 3600000 + 2000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn(); // call #5 -> rolls cleanly to tEnd+7200000
for (let z = 0; z < 25; z++) await tick();
const afterManualRow = getEl("matrix-body").children[0].textContent;

globalThis.__extra = { afterSwitchSymbol, afterSwitchRow, callsBeforeAuto, callsDuringAuto, callsAfterTickDuringAuto, afterAutoRow, afterManualRow };
"""
        d = run_app_scenario("", actions)["extra"]
        self.assertEqual(d["afterSwitchSymbol"], "NEW")
        self.assertIn("NEWUSDT", d["afterSwitchRow"])
        self.assertNotIn("OLDUSDT", d["afterSwitchRow"])
        # Auto-refresh fired call #3; tick during in-flight auto-refresh did NOT spawn duplicate call #4!
        self.assertEqual(d["callsBeforeAuto"], 2)
        self.assertEqual(d["callsDuringAuto"], 3)
        self.assertEqual(d["callsAfterTickDuringAuto"], 3)
        # Stale rollover resolution MUST NOT revert auto-refresh's new cycle!
        self.assertIn("预测 +0.0013%", d["afterAutoRow"])
        self.assertNotIn("已过期", d["afterAutoRow"])
        # Manual refresh did not deadlock rollover tracker
        self.assertIn("AUTUSDT", d["afterManualRow"])
        self.assertIn("00:59:58", d["afterManualRow"])

    def test_r2_16_runsearch_error_retry_button_not_stuck_disabled(self) -> None:
        """Round 3 MEDIUM regression: erroring slowest row in initial runSearch & silent rollover manual refresh must re-enable Retry button."""
        # Path 1: initial runSearch("BTC") where OKX resolves last with HTTP 503
        act_initial = """
const findBtn = (node, id) => {
  if (!node) return null;
  if (node.dataset && node.dataset.retryId === id) return node;
  for (const ch of (node.children || [])) {
    const found = findBtn(ch, id);
    if (found) return found;
  }
  return null;
};
let resolveOkxErr;
let okxCalls = 0;
globalThis.fetch = async (url) => {
  const mk = (d, ok = true, status = 200) => ({ ok, status, headers: { get() { return null; } }, async json() { return d; } });
  if (url.includes("okx.com/api/v5/public/funding-rate")) {
    okxCalls += 1;
    if (okxCalls === 1) {
      return new Promise((r) => { resolveOkxErr = () => r(mk({ code: "50001", msg: "down" }, false, 503)); });
    }
    return mk({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(1797854400000), prevFundingTime: String(1797850800000), nextFundingTime: String(1797858000000), fundingRate: "0.0001", minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", formulaType: "withRate", method: "current_period", ts: String(Date.now()) }] });
  }
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(Date.now()) }] });
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: [] });
  return mk({}, false, 404);
};
getEl("symbol-input").value = "BTC";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 20; z++) await tick();
resolveOkxErr();
for (let z = 0; z < 25; z++) await tick();
const okxRow = getEl("matrix-body").children.find((r) => r.dataset?.exchangeId === "okx");
const hlRow = getEl("matrix-body").children.find((r) => r.dataset?.exchangeId === "hyperliquid");
const okxBtn = findBtn(okxRow, "okx");
const beforeClick = {
  okxCalls,
  btnText: okxBtn?.textContent,
  disabledProp: okxBtn?.disabled,
  disabledAttr: okxBtn?.attrs?.disabled ?? null,
  refreshDisabled: getEl("refresh-btn").disabled,
  hlRowText: hlRow?.textContent || "",
};
okxBtn.dispatch("click");
for (let z = 0; z < 25; z++) await tick();
globalThis.__extra = { beforeClick, afterClickOkxCalls: okxCalls };
"""
        d1 = run_app_scenario("", act_initial)["extra"]
        self.assertEqual(d1["beforeClick"]["okxCalls"], 1)
        self.assertEqual(d1["beforeClick"]["btnText"], "重试")
        self.assertFalse(d1["beforeClick"]["disabledProp"])
        self.assertIsNone(d1["beforeClick"]["disabledAttr"])
        self.assertFalse(d1["beforeClick"]["refreshDisabled"])
        self.assertEqual(d1["afterClickOkxCalls"], 2)
        # Round 3 LOW #2 check: Hyperliquid error row retains its Tier 3 label
        self.assertIn("Tier 3 实时反推", d1["beforeClick"]["hlRowText"])

        # Path 2: silent manual refresh (refresh-btn) during active Binance rollover returns HTTP 503
        act_silent = """
const findBtn = (node, id) => {
  if (!node) return null;
  if (node.dataset && node.dataset.retryId === id) return node;
  for (const ch of (node.children || [])) {
    const found = findBtn(ch, id);
    if (found) return found;
  }
  return null;
};
const tEnd = 1797854400000;
let now = tEnd - 55000;
Date.now = () => now;
let piCalls = 0;
globalThis.fetch = async (url) => {
  const mk = (d, ok = true, status = 200) => ({ ok, status, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("binance.com")) return mk({}, false, 404);
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", baseAsset: "BTW", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  if (url.includes("premiumIndex?")) {
    piCalls += 1;
    if (piCalls >= 2) return mk({}, false, 503);
    return mk({ symbol: "BTWUSDT", interestRate: "0.0001", time: now, nextFundingTime: tEnd });
  }
  if (url.includes("premiumIndexKlines?")) {
    return mk(Array.from({ length: 59 }, (_, i) => [tEnd - 3600000 + i * 60000, "0", "0", "0", "-0.18", "0", tEnd - 3600000 + (i + 1) * 60000 - 1]));
  }
  if (url.includes("fundingRate?")) return mk([]);
  return mk({}, false, 404);
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let z = 0; z < 25; z++) await tick();
now = tEnd + 1000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn(); // creates active rollover tracker & fails with 503
for (let z = 0; z < 25; z++) await tick();
const bnRowTick = getEl("matrix-body").children.find((r) => r.dataset?.exchangeId === "binance");
const tickBtn = findBtn(bnRowTick, "binance");
const afterTick = { text: tickBtn?.textContent, disabledProp: tickBtn?.disabled, disabledAttr: tickBtn?.attrs?.disabled ?? null };
// Now trigger silent manual refresh while rollover tracker is active -> returns HTTP 503
getEl("refresh-btn").dispatch("click");
for (let z = 0; z < 25; z++) await tick();
const bnRowRefresh = getEl("matrix-body").children.find((r) => r.dataset?.exchangeId === "binance");
const refreshBtn = findBtn(bnRowRefresh, "binance");
globalThis.__extra = {
  afterTick,
  afterRefresh: {
    text: refreshBtn?.textContent,
    disabledProp: refreshBtn?.disabled,
    disabledAttr: refreshBtn?.attrs?.disabled ?? null,
    topRefreshDisabled: getEl("refresh-btn").disabled,
    piCalls,
  },
};
"""
        d2 = run_app_scenario("", act_silent)["extra"]
        self.assertEqual(d2["afterTick"]["text"], "重试")
        self.assertFalse(d2["afterTick"]["disabledProp"])
        self.assertIsNone(d2["afterTick"]["disabledAttr"])
        self.assertEqual(d2["afterRefresh"]["text"], "重试")
        self.assertFalse(d2["afterRefresh"]["disabledProp"])
        self.assertIsNone(d2["afterRefresh"]["disabledAttr"])
        self.assertFalse(d2["afterRefresh"]["topRefreshDisabled"])
        self.assertEqual(d2["afterRefresh"]["piCalls"], 3)


class TestRound4RegressionSuite(unittest.TestCase):
    def test_r4_1_period_param_consistency_and_rollover(self) -> None:
        """P0: 4h->1h, 1h->4h, 8h->4h, 4h->4h, time-first, param-first, fallback-default, multi-period sleep, symbol switch, and cross-venue audit."""
        # Unit-level consistency matrix via pure validatePeriodConsistency
        js = """
const T = 1797854400000;
const H = 3600000;
const results = {
  lag4to1: validatePeriodConsistency({
    tStartMs: T - 3 * H, tEndMs: T + H, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  lag1to4: validatePeriodConsistency({
    tStartMs: T + 3 * H, tEndMs: T + 4 * H, intervalHours: 1, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  lag1to4Initial: validatePeriodConsistency({
    tStartMs: T + 3 * H, tEndMs: T + 4 * H, intervalHours: 1, exchangeNowMs: T + 1000,
    previousFundingTime: null, intervalSource: "fundingInfo", requireReliableIntervalSource: false, requireActiveWindow: false,
  }),
  lag8to4: validatePeriodConsistency({
    tStartMs: T - 4 * H, tEndMs: T + 4 * H, intervalHours: 8, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  ok4to4: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + 4 * H, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  paramUpdatedFirstOldEnd: validatePeriodConsistency({
    tStartMs: T - H, tEndMs: T, intervalHours: 1, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  fallbackDefaultRejected: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + 8 * H, intervalHours: 8, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fallback_default", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  bitgetCacheFallbackRejected: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + 4 * H, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fallback_contracts_cache", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  sleepConfirmedBySettlement: validatePeriodConsistency({
    tStartMs: T + 8 * H, tEndMs: T + 12 * H, intervalHours: 4, exchangeNowMs: T + 10 * H + 300000,
    previousFundingTime: T, latestSettledTimeMs: T + 8 * H, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  sleepRejectedByNewerSettlement: validatePeriodConsistency({
    tStartMs: T + 7 * H, tEndMs: T + 11 * H, intervalHours: 4, exchangeNowMs: T + 10 * H + 1000,
    previousFundingTime: T, latestSettledTimeMs: T + 10 * H, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  sleepNoSettlementAvailable: validatePeriodConsistency({
    tStartMs: T + 8 * H, tEndMs: T + 12 * H, intervalHours: 4, exchangeNowMs: T + 10 * H + 300000,
    previousFundingTime: T, latestSettledTimeMs: null, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  sleepStaleOldSettlementAfterGrace: validatePeriodConsistency({
    tStartMs: T + 8 * H, tEndMs: T + 12 * H, intervalHours: 4, exchangeNowMs: T + 8 * H + 120000,
    previousFundingTime: T, latestSettledTimeMs: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  sleepAdjacentMaskingLag: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + 4 * H, intervalHours: 4, exchangeNowMs: T + 3 * H + 60000,
    previousFundingTime: T, latestSettledTimeMs: T + 3 * H, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  spanMismatch: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + 2 * H, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: T, intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
};
emit(results);
"""
        r = run_js_harness(js)
        self.assertFalse(r["lag4to1"]["valid"])
        self.assertEqual(r["lag4to1"]["code"], "period_overlap_conflict")
        self.assertFalse(r["lag1to4"]["valid"])
        self.assertEqual(r["lag1to4"]["code"], "window_in_future")
        self.assertFalse(r["lag1to4Initial"]["valid"])
        self.assertEqual(r["lag1to4Initial"]["code"], "window_in_future")
        self.assertFalse(r["lag8to4"]["valid"])
        self.assertEqual(r["lag8to4"]["code"], "period_overlap_conflict")
        self.assertTrue(r["ok4to4"]["valid"])
        self.assertFalse(r["paramUpdatedFirstOldEnd"]["valid"])
        self.assertEqual(r["paramUpdatedFirstOldEnd"]["code"], "window_already_ended")
        self.assertFalse(r["fallbackDefaultRejected"]["valid"])
        self.assertEqual(r["fallbackDefaultRejected"]["code"], "unreliable_interval_source")
        self.assertFalse(r["bitgetCacheFallbackRejected"]["valid"])
        self.assertTrue(r["sleepConfirmedBySettlement"]["valid"])
        self.assertTrue(r["sleepConfirmedBySettlement"]["multiPeriodRecovered"])
        self.assertFalse(r["sleepRejectedByNewerSettlement"]["valid"])
        self.assertEqual(r["sleepRejectedByNewerSettlement"]["code"], "latest_settlement_mismatch")
        self.assertTrue(r["sleepNoSettlementAvailable"]["valid"])
        self.assertTrue(r["sleepNoSettlementAvailable"]["multiPeriodRecovered"])
        self.assertFalse(r["sleepStaleOldSettlementAfterGrace"]["valid"])
        self.assertFalse(r["sleepAdjacentMaskingLag"]["valid"])
        self.assertFalse(r["spanMismatch"]["valid"])

        # End-to-end app test: 4h->1h param lag, missing fundingInfo fallback, sleep multi-period recovery, symbol switch isolation
        act_lag = """
const end = 1797854400000;
let dt = -55000, npi = 0, nfi = 0;
Date.now = () => end + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) {
    nfi++;
    if (dt >= 0 && dt < 5000) return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 4, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
    if (dt >= 5000 && dt < 10000) return mk([]); // missing -> fallback_default must NOT confirm rollover
    return mk([{ symbol: "BTWUSDT", fundingIntervalHours: dt < 0 ? 4 : 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  }
  const next = dt < 0 ? end : end + 3600000;
  if (url.includes("premiumIndex?")) {
    npi++;
    return mk({ nextFundingTime: next, interestRate: "0.0001", time: Date.now() });
  }
  if (url.includes("premiumIndexKlines?")) {
    const start = Number(url.match(/startTime=(\\d+)/)[1]);
    const rows = [];
    for (let t = start; t <= Date.now() && t < next; t += 60000) rows.push([t, 0, 0, 0, t < end ? -0.08 : 0, 0, t + 59999]);
    return mk(rows);
  }
  if (url.includes("fundingRate?")) return mk([]);
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
const trace = [];
for (const when of [-55000, 1000, 6000, 16000, 62000]) {
  dt = when;
  if (when > 0) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 35; i++) await tick();
  trace.push({ when, npi, nfi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        t_out = {x["when"]: x for x in run_app_scenario("", act_lag)["extra"]}
        self.assertEqual(t_out[-55000]["kpi"], "1")
        self.assertIn("周期参数同步中", t_out[1000]["row"])
        self.assertIn("正满: —", t_out[1000]["row"])
        self.assertEqual(t_out[1000]["kpi"], "0")
        self.assertEqual(t_out[1000]["nfi"], 2)
        self.assertEqual(t_out[6000]["nfi"], 3)  # fallback_default [] rejected!
        self.assertIn("周期参数同步中", t_out[6000]["row"])
        self.assertEqual(t_out[6000]["kpi"], "0")
        self.assertEqual(t_out[16000]["nfi"], 4)  # cache invalidated & refreshed!
        self.assertIn("1h · ", t_out[16000]["row"])
        self.assertIn("0.0% (0/60)", t_out[16000]["row"])
        self.assertIn("预测 +0.0013%", t_out[16000]["row"])
        self.assertEqual(t_out[16000]["kpi"], "0")
        self.assertEqual(t_out[62000]["npi"], 4)  # stopped retrying after recovery

        # End-to-end sleep across multiple periods (Binance 4h, wake at T + 10h05m) + mid-rollover symbol switch
        act_sleep = """
const end = 1797854400000;
const H = 3600000;
let now = end - 55000;
Date.now = () => now;
let resolveSlow = null;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [
    { symbol: "SLPSTUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
    { symbol: "BTCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" },
  ] });
  if (url.includes("fundingInfo")) return mk([
    { symbol: "SLPSTUSDT", fundingIntervalHours: 4, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" },
    { symbol: "BTCUSDT", fundingIntervalHours: 8, adjustedFundingRateCap: "0.003", adjustedFundingRateFloor: "-0.003" },
  ]);
  if (url.includes("symbol=SLPSTUSDT") && url.includes("premiumIndex?")) {
    if (now > end && now < end + 2000) {
      return new Promise((res) => { resolveSlow = () => res(mk({ symbol: "SLPSTUSDT", nextFundingTime: end + 4 * H, interestRate: "0.0001", time: now })); });
    }
    const next = now < end ? end : end + 12 * H;
    return mk({ symbol: "SLPSTUSDT", nextFundingTime: next, interestRate: "0.0001", time: now });
  }
  if (url.includes("symbol=SLPSTUSDT") && url.includes("premiumIndexKlines?")) {
    const start = now < end ? end - 4 * H : end + 8 * H;
    return mk([[start, 0, 0, 0, "0.001", 0, start + 59999]]);
  }
  if (url.includes("symbol=SLPSTUSDT") && url.includes("fundingRate?")) {
    return mk(now >= end + 8 * H ? [{ fundingTime: end + 8 * H, fundingRate: "0.0001" }] : []);
  }
  if (url.includes("symbol=BTCUSDT") && url.includes("premiumIndex?")) {
    return mk({ symbol: "BTCUSDT", nextFundingTime: end + 8 * H, interestRate: "0.0001", time: now });
  }
  if (url.includes("symbol=BTCUSDT") && url.includes("premiumIndexKlines?")) {
    return mk([[end, 0, 0, 0, "0.0002", 0, end + 59999]]);
  }
  return mk([]);
};
getEl("symbol-input").value = "SLPST";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
// Wake after 10h05m sleep -> should recover cleanly to [end+8h, end+12h]
now = end + 10 * H + 300000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 35; i++) await tick();
const afterSleepRow = getEl("matrix-body").children[0].textContent;
// Switch symbol while a slow rollover request is in flight for SLPST
now = end + 1000;
getEl("symbol-input").value = "SLPST";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 10; i++) await tick();
getEl("symbol-input").value = "BTC";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
if (resolveSlow) resolveSlow();
for (let i = 0; i < 20; i++) await tick();
const btcRow = getEl("matrix-body").children[0].textContent;
globalThis.__extra = { afterSleepRow, btcRow };
"""
        s_out = run_app_scenario("", act_sleep)["extra"]
        self.assertIn("4h · ", s_out["afterSleepRow"])
        self.assertNotIn("周期参数同步中", s_out["afterSleepRow"])
        self.assertIn("BTCUSDT", s_out["btcRow"])
        self.assertNotIn("SLPSTUSDT", s_out["btcRow"])

        # Cross-venue audit: Bitget fallback_contracts_cache & Aster/Bybit/Gate/OKX interval sources
        js_venues = f"""
const start = 1798610400000, end = start + 3600000, now = start + 5000;
Date.now = () => now;
const mk = (d) => makeResp(d, 200);
// Bitget missing fundingRateInterval -> fallback_contracts_cache
invalidateExchangeCache();
globalThis.fetch = async (url) => {{
  if (url.includes("/contracts?")) return mk({{ code: "00000", data: [{{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal", fundInterval: "4" }}] }});
  if (url.includes("/current-fund-rate?")) return mk({{ requestTime: now, code: "00000", data: [{{ symbol: "BTCUSDT", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02", fundingRate: "0.0001" }}] }});
  if (url.includes("/ticker?")) return mk({{ code: "00000", data: [{{ symbol: "BTCUSDT", ts: String(now) }}] }});
  if (url.includes("/v3/market/candles")) return mk({{ code: "00000", data: [[start, 0, 0, 0, "0.001"]] }});
  return mk({{ code: "00000", data: [] }});
}};
const bg = await fetchExchange("bitget", "BTC");
// OKX missing prevFundingTime -> funding-rate-next
invalidateExchangeCache();
globalThis.fetch = async (url) => {{
  if (url.includes("/public/time")) return mk({{ code: "0", data: [{{ ts: String(now) }}] }});
  if (url.includes("/public/funding-rate?")) return mk({{ code: "0", data: [{{ instId: "BTC-USDT-SWAP", fundingTime: String(end), nextFundingTime: String(end + 3600000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", method: "current_period", formulaType: "withRate", ts: String(now) }}] }});
  if (url.includes("/public/premium-history")) return mk({{ code: "0", data: [{{ ts: String(start + 1000), premium: "0.001" }}] }});
  return mk({{ code: "0", data: [] }});
}};
const okx = await fetchExchange("okx", "BTC");
emit({{ bgIvSrc: bg.paramSources.intervalHours, okxIvSrc: okx.paramSources.intervalHours }});
"""
        v_out = run_js_harness(js_venues)
        self.assertEqual(v_out["bgIvSrc"], "fallback_contracts_cache")
        self.assertEqual(v_out["okxIvSrc"], "funding-rate-next")

    def test_r4_2_empty_new_period_market_data_recovery(self) -> None:
        """P1: First empty [], 3 consecutive [], malformed HTTP 200, k=0 provisional allowed (not in wPast), finite backoff, permanent exit for unlisted/noRate."""
        act_empty = """
const end = 1797854400000;
let dt = -55000, npi = 0;
let mode = "recover4"; // recover4: 3 empty calls then valid; finite: always empty
Date.now = () => end + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "EMPUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "EMPUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  const next = dt < 0 ? end : end + 3600000;
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: next, interestRate: "0.0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    if (dt < 0) return mk(Array.from({ length: 59 }, (_, i) => [end - 3600000 + i * 60000, 0, 0, 0, "0.001", 0, end - 3600000 + (i + 1) * 60000 - 1]));
    if (mode === "recover4" && npi === 2) return mk([]);
    if (mode === "recover4" && npi === 3) return mk([{}]); // HTTP 200 missing fields
    if (mode === "recover4" && npi === 4) return mk([[]]); // HTTP 200 malformed row
    if (mode === "finite") return mk([]);
    return mk([[end, 0, 0, 0, "0.002", 0, end + 59999]]); // k=0 unclosed provisional bar
  }
  return mk([]);
};
getEl("symbol-input").value = "EMP";
getEl("search-form").dispatch("submit");
const trace = [];
// Rollover delays: +1s(npi=2), +6s(npi=3), +16s(npi=4), +36s(npi=5 recovers!), +66s(no retry), +180s(no retry)
for (const when of [-55000, 1000, 6000, 16000, 36000, 66000, 180000]) {
  dt = when;
  if (when > 0) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 35; i++) await tick();
  trace.push({ when, npi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        r_out = {x["when"]: x for x in run_app_scenario("", act_empty)["extra"]}
        self.assertIn("等待新周期行情", r_out[1000]["row"])
        self.assertEqual(r_out[1000]["kpi"], "0")
        self.assertIn("等待新周期行情", r_out[6000]["row"])
        self.assertIn("等待新周期行情", r_out[16000]["row"])
        self.assertEqual(r_out[36000]["npi"], 5)
        self.assertIn("0.0% (0/60)", r_out[36000]["row"])  # provisional NOT counted in wPast/k
        self.assertIn("今 +0.2000%", r_out[36000]["row"])
        self.assertIn("预测 +0.0187%", r_out[36000]["row"])  # (0.002 - 0.0005) / 8 = 0.0001875 (IEEE-754 0.018749999999999997%) -> +0.0187%
        self.assertEqual(r_out[66000]["npi"], 5)
        self.assertEqual(r_out[180000]["npi"], 5)

        # Finite backoff stops after 6 rollover attempts when market data stays empty
        act_finite = act_empty.replace('let mode = "recover4";', 'let mode = "finite";').replace(
            "[-55000, 1000, 6000, 16000, 36000, 66000, 180000]",
            "[-55000, 1000, 6000, 16000, 36000, 66000, 126000, 186000, 300000]",
        )
        f_out = {x["when"]: x for x in run_app_scenario("", act_finite)["extra"]}
        self.assertEqual(f_out[126000]["npi"], 7)  # 1 initial + 6 rollover retries
        self.assertIn("新周期行情暂不可用", f_out[126000]["row"])
        self.assertEqual(f_out[186000]["npi"], 7)  # stopped auto-retrying!
        self.assertEqual(f_out[300000]["npi"], 7)

        # Permanent exit: OKX formulaType="noRate" & unlisted do NOT keep rollover retrying
        act_perm = """
const end = 1797854400000;
let dt = -55000, okxCalls = 0;
Date.now = () => end + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(Date.now()) }] });
  if (url.includes("okx.com/api/v5/public/funding-rate?")) {
    okxCalls++;
    return mk({ code: "0", data: [{ instId: "NOR-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(end - 3600000), nextFundingTime: String(end + 3600000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", formulaType: "noRate", method: "current_period", ts: String(Date.now()) }] });
  }
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: [] });
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "NOR";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
for (const when of [1000, 10000, 70000]) {
  dt = when;
  for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 20; i++) await tick();
}
globalThis.__extra = { okxCalls };
"""
        self.assertEqual(run_app_scenario("", act_perm)["extra"]["okxCalls"], 1)

    def test_r4_3_premium_staleness_vs_quote_lag(self) -> None:
        """P1: Aster-like quote normal (0.3s) + premium stale (108s), provisional live, missing 1 vs 3+, normal 1m boundary, recovery clears stale."""
        act_stale = """
const start = 1798614000000;
const end = start + 3600000;
let now = start + 31 * 60000 + 48253; // 07:31:48.253Z
let phase = "stale1";
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("asterdex.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 1, fundingFeeCap: 0.02, fundingFeeFloor: -0.02, interestRate: "0.0001" }]);
  if (url.includes("premiumIndex?")) return mk({ symbol: "BTWUSDT", nextFundingTime: end, interestRate: "0.0001", time: now - 253 });
  if (url.includes("premiumIndexKlines?")) {
    const count = phase === "stale1" ? 30 : phase === "stale3" ? 28 : 31;
    const rows = Array.from({ length: count }, (_, i) => [start + i * 60000, "0", "0", "0", "0.001", "0", start + (i + 1) * 60000 - 1]);
    if (phase === "prov") rows.push([start + 31 * 60000, "0", "0", "0", "0.002", "0", start + 32 * 60000 - 1]);
    return mk(rows);
  }
  return mk([]);
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 35; i++) await tick();
const asterRow = getEl("matrix-body").children[2];
const stale1Text = asterRow.textContent;
asterRow.dispatch("click");
await tick();
const stale1Drawer = getEl("matrix-body").children[3].textContent;
const stale1KpiSub = getEl("kpi-capped-sub").textContent;
phase = "stale3";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 35; i++) await tick();
const stale3Text = getEl("matrix-body").children[2].textContent;
phase = "prov";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 35; i++) await tick();
const provText = getEl("matrix-body").children[2].textContent;
const provDrawer = getEl("matrix-body").children[3].textContent;
phase = "normal31";
now = start + 31 * 60000 + 3000; // inside 5s grace for minute 31; 31 closed bars present
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 35; i++) await tick();
const normalGraceText = getEl("matrix-body").children[2].textContent;
globalThis.__extra = { stale1Text, stale1Drawer, stale1KpiSub, stale3Text, provText, provDrawer, normalGraceText };
"""
        d = run_app_scenario("", act_stale)["extra"]
        self.assertIn("溢价滞后", d["stale1Text"])
        self.assertIn("沿用上次收盘溢价 · 滞后 108s", d["stale1Text"])
        self.assertNotIn("正常", d["stale1Text"])
        self.assertIn("报价更新时间 / 滞后", d["stale1Drawer"])
        self.assertIn("滞后 0.3s", d["stale1Drawer"])
        self.assertIn("滞后 108.3s", d["stale1Drawer"])
        self.assertIn("不含", d["stale1KpiSub"])
        self.assertIn("数据不足", d["stale3Text"])
        self.assertIn("溢价滞后", d["stale3Text"])
        self.assertNotIn("溢价滞后", d["provText"])
        self.assertIn("无精确更新时间", d["provDrawer"])
        self.assertNotIn("溢价滞后", d["normalGraceText"])
        self.assertIn("正常", d["normalGraceText"])

        # Cross-venue freshness separation check (Bybit/Gate/Bitget/HL don't forge fake quote/premium lag)
        js_sep = f"""
const start = 1798610400000, end = start + 3600000, now = start + 30 * 60000 + 10000;
Date.now = () => now;
const mk = (d) => makeResp(d, 200);
invalidateExchangeCache();
globalThis.fetch = async (url) => {{
  if (url.includes("hyperliquid.xyz/info")) return mk([{{ universe: [{{ name: "BTC" }}] }}, [{{ funding: "0.0000125", premium: "0.0001" }}]]);
  return makeResp({{}}, 404);
}};
const hl = await fetchExchange("hyperliquid", "BTC");
invalidateExchangeCache();
globalThis.fetch = async (url) => {{
  if (url.includes("bybit.com") && url.includes("instruments-info")) return mk({{ retCode: 0, result: {{ list: [{{ symbol: "BTCUSDT", status: "Trading", contractType: "LinearPerpetual", quoteCoin: "USDT", fundingInterval: "60", upperFundingRate: "0.01", lowerFundingRate: "-0.01" }}] }} }});
  if (url.includes("bybit.com") && url.includes("tickers")) return mk({{ time: now, retCode: 0, result: {{ list: [{{ symbol: "BTCUSDT", nextFundingTime: String(end) }}] }} }});
  if (url.includes("bybit.com") && url.includes("premium-index-price-kline")) return mk({{ retCode: 0, result: {{ list: Array.from({{ length: 29 }}, (_, i) => [String(start + i * 60000), "0", "0", "0", "0.001"]).reverse() }} }});
  return makeResp({{}}, 404);
}};
const by = await fetchExchange("bybit", "BTC");
emit({{ hl, by }});
"""
        sep = run_js_harness(js_sep)
        self.assertIsNone(sep["hl"]["quoteLagMs"])
        self.assertIsNone(sep["hl"]["premiumLagMs"])
        self.assertEqual(sep["hl"]["pNowSource"], "live_provisional")
        self.assertIsNone(sep["by"]["quoteLagMs"])
        self.assertEqual(sep["by"]["pNowSource"], "stale_last_close")
        self.assertTrue(sep["by"]["isPremiumStale"])
        self.assertEqual(sep["by"]["premiumLagMs"], 70000)

    def test_r4_4_scenario_precision_and_exact_limit_status(self) -> None:
        """P2: step=any, 6+ digits preserved, >±10% un-clamped, unified IEEE-754 limit detection (no 1e-9 business tol), approaching guard."""
        html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="scenario-input"', html)
        self.assertIn('step="any"', html)
        self.assertNotIn('step="0.0001"', html)

        js = f"""
const M = 60, k = 59, wTot = 60, wPast = 59, wRem = 1;
const sPast = {json.dumps(BTW_CLOSES_60[:59])}.reduce((a, b) => a + b, 0);
const base = {{ weightMode: "equal", M, k, wTot, wPast, wRem, sPast, intervalHours: 1, interest8h: 0.0001, fMin: -0.02, fMax: 0.02, pNow: {BTW_CLOSES_60[59]} }};
const pBase = evaluateMarketPrediction(base);
const pHit = evaluateMarketPrediction({{ ...base, assumedRemainingPremium: -0.19872736 }});
const pNear1 = evaluateMarketPrediction({{ ...base, assumedRemainingPremium: -0.19872700 }});
const pNear2 = evaluateMarketPrediction({{ ...base, assumedRemainingPremium: -0.19872651 }});
const pZeroStill = evaluateMarketPrediction({{ ...base, sPast: -10.0, assumedRemainingPremium: 0 }});
// Positive/negative symmetry across 1h/2h/4h/8h with last 1 sample
const sym = [];
for (const N of [1, 2, 4, 8]) {{
  const m = N * 60, wp = m - 1, wr = 1;
  const x = {{ weightMode: "equal", M: m, k: wp, wTot: m, wPast: wp, wRem: wr, sPast: 0, intervalHours: N, interest8h: 0.0, fMin: -0.02, fMax: 0.02, pNow: 0 }};
  const e = evaluateMarketPrediction(x);
  for (const [side, v, sign] of [["cap", e.pCap, 1], ["floor", e.pFloor, -1]]) {{
    const d = getCriticalDigits(v, true);
    const entered = Number(roundCriticalPct(v, side, d).toFixed(d)) / 100;
    const hit = evaluateMarketPrediction({{ ...x, assumedRemainingPremium: entered }});
    const back = Number(((entered * 100) - sign * 10 ** (-d)).toFixed(d)) / 100;
    const miss = evaluateMarketPrediction({{ ...x, assumedRemainingPremium: back }});
    sym.push({{ N, side, hitStatus: hit.statusCode, missStatus: miss.statusCode, missBeyond: sign * miss.fPred < 0.02 - 1e-14 }});
  }}
}}
emit({{
  pFloor: pBase.pFloor,
  hit: {{ status: pHit.statusCode, side: pHit.limitHitSide, f: pHit.fPred }},
  near1: {{ status: pNear1.statusCode, side: pNear1.limitHitSide, f: pNear1.fPred }},
  near2: {{ status: pNear2.statusCode, side: pNear2.limitHitSide, f: pNear2.fPred }},
  zeroStill: pZeroStill.statusCode,
  limTinyGap: getFundingLimitStatus(-0.01999999927, -0.02, 0.02),
  limExact: getFundingLimitStatus(-0.02, -0.02, 0.02),
  sym,
}});
"""
        d = run_js_harness(js)
        self.assertEqual(d["hit"]["status"], "cap_neg")
        self.assertEqual(d["hit"]["side"], "neg")
        self.assertEqual(d["near1"]["status"], "approaching_neg")
        self.assertIsNone(d["near1"]["side"])
        self.assertEqual(d["near2"]["status"], "approaching_neg")
        self.assertIsNone(d["limTinyGap"])
        self.assertEqual(d["limExact"], "neg")
        self.assertEqual(d["zeroStill"], "cap_neg_zero_rem")
        for row in d["sym"]:
            self.assertTrue(row["hitStatus"].startswith("cap_"), row)
            if row["missBeyond"]:
                self.assertFalse(row["missStatus"].startswith("cap_"), row)

        # UI test: -19.872736% vs -19.872651%, -19.872700% not negative cap, >±10% preserved, slider <-> manual switch
        act_ui = f"""
const end = {BTW_END_MS};
Date.now = () => end - 55000;
const closes = {json.dumps(BTW_CLOSES_60)};
globalThis.fetch = async (url) => {{
  const mk = (d) => ({{ ok: true, status: 200, headers: {{ get() {{ return null; }} }}, async json() {{ return d; }} }});
  if (!url.includes("fapi.binance.com")) return {{ ok: false, status: 404, headers: {{ get() {{ return null; }} }}, async json() {{ return {{}}; }} }};
  if (url.endsWith("/time")) return mk({{ serverTime: Date.now() }});
  if (url.includes("exchangeInfo")) return mk({{ symbols: [{{ symbol: "BTWUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }}] }});
  if (url.includes("fundingInfo")) return mk([{{ symbol: "BTWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }}]);
  if (url.includes("premiumIndex?")) return mk({{ nextFundingTime: end, interestRate: "0.0001", time: Date.now() }});
  if (url.includes("premiumIndexKlines?")) return mk(closes.map((p, i) => [{BTW_START_MS} + i * 60000, p, p, p, p, 0, {BTW_START_MS} + (i + 1) * 60000 - 1]));
  return mk([]);
}};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
const runInput = async (val) => {{
  getEl("scenario-input").value = val;
  getEl("scenario-input").dispatch("input");
  await tick();
  return {{
    top: getEl("scenario-status").textContent,
    kpi: getEl("kpi-capped").textContent,
    row: getEl("matrix-body").children[0].textContent,
    slider: getEl("scenario-slider").value,
  }};
}};
const a = await runInput("-19.872736");
const b = await runInput("-19.872700");
const c = await runInput("-19.872651");
const over = await runInput("15.123456");
getEl("scenario-slider").value = "2.5";
getEl("scenario-slider").dispatch("input");
await tick();
const afterSlider = {{ input: getEl("scenario-input").value, top: getEl("scenario-status").textContent }};
globalThis.__extra = {{ a, b, c, over, afterSlider }};
"""
        u = run_app_scenario("", act_ui)["extra"]
        self.assertIn("-19.872736%", u["a"]["top"])
        self.assertIn("-19.872736%", u["a"]["row"])
        self.assertEqual(u["a"]["kpi"], "1")
        self.assertEqual(u["a"]["slider"], "-10")
        self.assertIn("-19.872700%", u["b"]["top"])
        self.assertEqual(u["b"]["kpi"], "0")
        self.assertIn("逼近负满", u["b"]["row"])
        self.assertIn("-1.9999999%", u["b"]["row"])
        self.assertIn("-19.872651%", u["c"]["top"])
        self.assertEqual(u["c"]["kpi"], "0")
        self.assertIn("+15.123456%", u["over"]["top"])
        self.assertEqual(u["over"]["slider"], "10")
        self.assertEqual(u["afterSlider"]["input"], "2.5")
        self.assertIn("+2.50%", u["afterSlider"]["top"])

    def test_r4_5_hyperliquid_one_sided_bound_rounding(self) -> None:
        """P2: HL one-sided conservative bounds round outward (>= floor, <= ceil), no -0.00000%, 10000 random inequalities hold."""
        act_hl = """
const now = 1798615800000;
const cap = CAP_SIGN;
Date.now = () => now;
globalThis.fetch = async (url) => {
  if (url.includes("hyperliquid.xyz")) {
    return { ok: true, status: 200, headers: { get() { return null; } }, async json() { return [{ universe: [{ name: "BTW" }] }, [{ funding: String(cap * 0.005), premium: String(cap * 0.0000098) }]]; } };
  }
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 35; i++) await tick();
const row = getEl("matrix-body").children[6];
const rowText = row.textContent;
row.dispatch("click");
await tick();
const drawerText = getEl("matrix-body").children[7].textContent;
globalThis.__extra = { rowText, drawerText, kpi: getEl("kpi-capped").textContent };
"""
        pos = run_app_scenario("", act_hl.replace("CAP_SIGN", "1"))["extra"]
        neg = run_app_scenario("", act_hl.replace("CAP_SIGN", "-1"))["extra"]
        self.assertIn("预测 >= +0.24693%", pos["rowText"])
        self.assertNotIn("+0.24694%", pos["rowText"])
        self.assertIn("预测结算费率>= +0.24693%", pos["drawerText"])
        self.assertEqual(pos["kpi"], "0")
        self.assertIn("预测 <= -0.24693%", neg["rowText"])
        self.assertNotIn("-0.24694%", neg["rowText"])
        self.assertIn("预测结算费率<= -0.24693%", neg["drawerText"])
        self.assertEqual(neg["kpi"], "0")

        # Pure property test: exact boundaries, near-zero tiny numbers, no -0.00000%, 10,000 random values
        js_prop = """
const samples = [0, -0, 1e-12, -1e-12, 1e-9, -1e-9, 0.0024693, -0.0024693, 0.0024693625, -0.0024693625, 0.005, -0.005];
let bad = 0, negZero = 0;
let seed = 42;
const rand = () => { seed = (seed * 1664525 + 1013904223) >>> 0; return seed / 4294967296; };
for (let i = 0; i < 10000; i++) samples.push((rand() - 0.5) * 0.02);
for (const v of samples) {
  const loStr = formatOneSidedBoundPct(v, ">=", 5);
  const hiStr = formatOneSidedBoundPct(v, "<=", 5);
  if (loStr.includes("-0.00000%") || hiStr.includes("-0.00000%")) negZero++;
  const loVal = Number(loStr.replace(/^>=\\s+/, "").replace("%", "")) / 100;
  const hiVal = Number(hiStr.replace(/^<=\\s+/, "").replace("%", "")) / 100;
  if (!(loVal <= v)) bad++;
  if (!(hiVal >= v)) bad++;
}
emit({ bad, negZero, total: samples.length, tinyNegHi: formatOneSidedBoundPct(-1e-9, "<=", 5), tinyNegLo: formatOneSidedBoundPct(-1e-9, ">=", 5) });
"""
        pr = run_js_harness(js_prop)
        self.assertEqual(pr["bad"], 0)
        self.assertEqual(pr["negZero"], 0)
        self.assertEqual(pr["tinyNegHi"], "<= 0.00000%")
        self.assertEqual(pr["tinyNegLo"], ">= -0.00001%")

    def test_r4_6_audit_r1_fixes_regression(self) -> None:
        """Audit R1 fixes: period_syncing drawer/SVG/KPI masking, <=0 raw interval fallback, initial awaitingData retry, zero/same-sign 8dp guard, OKX/Bitget k=0 empty no-proxy, single stale banner."""
        # 1. Drawer/SVG/soonestEnd masking during period_syncing
        act_sync = """
const end = 1797854400000;
let dt = -55000;
Date.now = () => end + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "SYNUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "SYNUSDT", fundingIntervalHours: 4, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  const next = dt < 0 ? end : end + 3600000;
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: next, interestRate: "0.0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) {
    const start = Number(url.match(/startTime=(\\d+)/)[1]);
    const rows = [];
    for (let t = start; t <= Date.now() && t < next; t += 60000) rows.push([t, 0, 0, 0, t < end ? -0.08 : 0, 0, t + 59999]);
    return mk(rows);
  }
  return mk([]);
};
getEl("symbol-input").value = "SYN";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
dt = 1000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const row = getEl("matrix-body").children[0];
const rowText = row.textContent;
const soonestSync = getEl("kpi-soonest").textContent;
row.dispatch("click");
await tick();
const drawerSync = getEl("matrix-body").children[1].textContent;
globalThis.__extra = { rowText, soonestSync, drawerSync };
"""
        s = run_app_scenario("", act_sync)["extra"]
        self.assertIn("同步中 · —", s["rowText"])
        self.assertNotIn("00:59:59", s["rowText"])
        self.assertEqual(s["soonestSync"], "最近结算 —")
        self.assertIn("N=同步中", s["drawerSync"])
        self.assertIn("周期参数同步中，暂缓绘制走势", s["drawerSync"])
        self.assertNotIn("N=4h", s["drawerSync"])
        self.assertNotIn("180/240", s["drawerSync"])
        self.assertNotIn("<svg", s["drawerSync"])

        # 2. <= 0 raw intervals report fallback_default across Binance, Bybit, Aster, Gate + OKX/Bitget k=0 empty no-proxy + computeQuoteLagMs future
        js_iv = """
const start = 1798610400000, end = start + 3600000, now = start + 5000;
Date.now = () => now;
const mk = (d) => makeResp(d, 200);
invalidateExchangeCache();
globalThis.fetch = async (url) => {
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("fapi.binance.com/fapi/v1/exchangeInfo")) return mk({ symbols: [{ symbol: "BTCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fapi.binance.com/fapi/v1/fundingInfo")) return mk([{ symbol: "BTCUSDT", fundingIntervalHours: 0, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0.0001", time: now + 60000 });
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndexKlines")) return mk([]);
  if (url.includes("asterdex.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("asterdex.com/fapi/v1/exchangeInfo")) return mk({ symbols: [{ symbol: "BTCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("asterdex.com/fapi/v1/fundingInfo")) return mk([{ symbol: "BTCUSDT", fundingIntervalHours: -1, fundingFeeCap: 0.02, fundingFeeFloor: -0.02 }]);
  if (url.includes("asterdex.com/fapi/v1/premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0.0001", time: now });
  if (url.includes("asterdex.com/fapi/v1/premiumIndexKlines")) return mk([]);
  if (url.includes("bybit.com") && url.includes("instruments-info")) return mk({ retCode: 0, result: { list: [{ symbol: "BTCUSDT", status: "Trading", contractType: "LinearPerpetual", quoteCoin: "USDT", fundingInterval: "0", upperFundingRate: "0.02", lowerFundingRate: "-0.02" }] } });
  if (url.includes("bybit.com") && url.includes("tickers")) return mk({ time: now, retCode: 0, result: { list: [{ symbol: "BTCUSDT", nextFundingTime: String(end) }] } });
  if (url.includes("bybit.com") && url.includes("premium-index-price-kline")) return mk({ retCode: 0, result: { list: [] } });
  if (url.includes("gateio.ws") && url.endsWith("/contracts")) return mk([{ name: "BTC_USDT", status: "trading" }]);
  if (url.includes("gateio.ws") && url.endsWith("/BTC_USDT")) return mk({ name: "BTC_USDT", funding_interval: 0, funding_next_apply: end / 1000, funding_rate_limit: 0.02 });
  if (url.includes("gateio.ws") && url.includes("premium_index")) return mk([]);
  if (url.includes("gateio.ws") && url.includes("candlesticks")) return mk([]);
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(now) }] });
  if (url.includes("okx.com/api/v5/public/funding-rate?")) return mk({ code: "0", data: [{ instId: "BTC-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", method: "current_period", formulaType: "withRate", ts: String(now) }] });
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: [] });
  if (url.includes("bitget.com") && url.includes("/contracts?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal" }] });
  if (url.includes("bitget.com") && url.includes("/current-fund-rate?")) return mk({ requestTime: now, code: "00000", data: [{ symbol: "BTCUSDT", fundingRateInterval: "1", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02" }] });
  if (url.includes("bitget.com") && url.includes("/ticker?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", ts: String(now - 20000) }] });
  if (url.includes("bitget.com") && url.includes("/v3/market/candles")) return mk({ code: "00000", data: [] });
  return makeResp({}, 404);
};
const [bn, as, by, gt, okx, bg] = await Promise.all([
  fetchExchange("binance", "BTC"),
  fetchExchange("aster", "BTC"),
  fetchExchange("bybit", "BTC"),
  fetchExchange("gate", "BTC"),
  fetchExchange("okx", "BTC"),
  fetchExchange("bitget", "BTC"),
]);
emit({
  bnSrc: bn.paramSources.intervalHours, bnNote: bn.notes.join(" "), bnQuoteLag: bn.quoteLagMs,
  asSrc: as.paramSources.intervalHours, asNote: as.notes.join(" "),
  bySrc: by.paramSources.intervalHours,
  gtSrc: gt.paramSources.intervalHours,
  okxProxy: okx.isProxy, okxAwait: okx.awaitingPeriodData,
  bgProxy: bg.isProxy, bgAwait: bg.awaitingPeriodData, bgNote: bg.notes.join(" "),
});
"""
        iv = run_js_harness(js_iv)
        self.assertEqual(iv["bnSrc"], "fallback_default")
        self.assertIn("fundingInfo", iv["bnNote"])
        self.assertIsNone(iv["bnQuoteLag"])
        self.assertEqual(iv["asSrc"], "fallback_default")
        self.assertIn("fundingInfo", iv["asNote"])
        self.assertEqual(iv["bySrc"], "fallback_default")
        self.assertEqual(iv["gtSrc"], "fallback_default")
        self.assertFalse(iv["okxProxy"])
        self.assertFalse(iv["okxAwait"])  # k=0 OKX native fr.premium allowed!
        self.assertFalse(iv["bgProxy"])
        self.assertTrue(iv["bgAwait"])
        self.assertIn("行情更新滞后 20s", iv["bgNote"])

        # 3. Initial load awaitingPeriodData auto-retries with finite backoff and recovers with auto-refresh OFF
        act_init_empty = """
const start = 1797854400000, end = start + 3600000;
let now = start + 2000, calls = 0;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "IEUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "IEUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  if (url.includes("premiumIndex?")) { calls++; return mk({ nextFundingTime: end, interestRate: "0.0001", time: now }); }
  if (url.includes("premiumIndexKlines?")) return mk(calls < 2 ? [] : [[start, 0, 0, 0, "0.001", 0, start + 59999]]);
  return mk([]);
};
getEl("symbol-input").value = "IE";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
const before = { calls, row: getEl("matrix-body").children[0].textContent };
now = start + 7000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const after = { calls, row: getEl("matrix-body").children[0].textContent };
now = start + 30000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
globalThis.__extra = { before, after, finalCalls: calls };
"""
        ie = run_app_scenario("", act_init_empty)["extra"]
        self.assertIn("等待新周期行情", ie["before"]["row"])
        self.assertEqual(ie["before"]["calls"], 1)
        self.assertEqual(ie["after"]["calls"], 2)
        self.assertIn("预测 +0.0063%", ie["after"]["row"])
        self.assertEqual(ie["finalCalls"], 2)

        # 4. Initial period_syncing does NOT clear on fallback_default 8h retry
        act_init_sync = """
const end = 1797854400000;
let now = end + 1000, fiCall = 0;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "ISUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) {
    fiCall++;
    if (fiCall === 1) return mk([{ symbol: "ISUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
    if (fiCall === 2) return mk([]); // fallback_default must NOT clear period_syncing!
    return mk([{ symbol: "ISUSDT", fundingIntervalHours: 4, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  }
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: end + 4 * 3600000, interestRate: "0.0001", time: now });
  if (url.includes("premiumIndexKlines?")) return mk([[end, 0, 0, 0, "0", 0, end + 59999]]);
  return mk([]);
};
getEl("symbol-input").value = "IS";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
const r1 = getEl("matrix-body").children[0].textContent;
now = end + 6000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const r2 = getEl("matrix-body").children[0].textContent;
now = end + 16000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const r3 = getEl("matrix-body").children[0].textContent;
globalThis.__extra = { r1, r2, r3 };
"""
        is_out = run_app_scenario("", act_init_sync)["extra"]
        self.assertIn("周期参数同步中", is_out["r1"])
        self.assertIn("周期参数同步中", is_out["r2"])
        self.assertNotIn("周期参数同步中", is_out["r3"])
        self.assertIn("4h · ", is_out["r3"])

        # 5. Zero / same-sign bound collision guard at 8dp + single stale banner in drawer
        act_guard = """
const start = 1798614000000, end = start + 3600000;
let mode = "zeroMax";
Date.now = () => start + 30 * 60000;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "GRDUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) {
    const [lo, hi] = mode === "zeroMax" ? ["-0.02", "0"] : mode === "zeroMin" ? ["0", "0.02"] : ["-0.02", "-0.01"];
    return mk([{ symbol: "GRDUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: hi, adjustedFundingRateFloor: lo }]);
  }
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) {
    const p = mode === "zeroMax" ? "-0.00050000008" : mode === "zeroMin" ? "0.00050000008" : "-0.08050000008";
    return mk(Array.from({ length: 29 }, (_, i) => [start + i * 60000, 0, 0, 0, p, 0, start + (i + 1) * 60000 - 1]));
  }
  return mk([]);
};
getEl("symbol-input").value = "GRD";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
const rZeroMax = getEl("matrix-body").children[0].textContent;
mode = "zeroMin";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 30; i++) await tick();
const rZeroMin = getEl("matrix-body").children[0].textContent;
mode = "bothNeg";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 30; i++) await tick();
const rBothNeg = getEl("matrix-body").children[0].textContent;
globalThis.__extra = { rZeroMax, rZeroMin, rBothNeg };
"""
        g = run_app_scenario("", act_guard)["extra"]
        self.assertIn("-0.00000001%", g["rZeroMax"])
        self.assertIn("+0.00000001%", g["rZeroMin"])
        self.assertIn("-1.00000001%", g["rBothNeg"])

        # 6. Single stale banner (no duplicate note) in Aster drawer + stale okx_fr_premium orange banner
        act_banner = """
const start = 1798614000000, end = start + 3600000, now = start + 31 * 60000 + 48253;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (url.includes("asterdex.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("asterdex.com/fapi/v1/exchangeInfo")) return mk({ symbols: [{ symbol: "BNRUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("asterdex.com/fapi/v1/fundingInfo")) return mk([{ symbol: "BNRUSDT", fundingIntervalHours: 1, fundingFeeCap: 0.02, fundingFeeFloor: -0.02, interestRate: "0.0001" }]);
  if (url.includes("asterdex.com/fapi/v1/premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0.0001", time: now - 253 });
  if (url.includes("asterdex.com/fapi/v1/premiumIndexKlines?")) return mk(Array.from({ length: 30 }, (_, i) => [start + i * 60000, "0", "0", "0", "0.001", "0", start + (i + 1) * 60000 - 1]));
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(now) }] });
  if (url.includes("okx.com/api/v5/public/funding-rate?")) return mk({ code: "0", data: [{ instId: "BNR-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", method: "current_period", formulaType: "withRate", ts: String(now - 90000) }] });
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: Array.from({ length: 31 }, (_, i) => ({ ts: String(start + i * 60000 + 1000), premium: "0.001" })) });
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BNR";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 35; i++) await tick();
getEl("matrix-body").children[2].dispatch("click");
await tick();
const asterDrawer = getEl("matrix-body").children[3].textContent;
getEl("matrix-body").children[4].dispatch("click");
await tick();
const okxDrawer = getEl("matrix-body").children[5].textContent;
globalThis.__extra = {
  asterStaleCount: (asterDrawer.match(/溢价滞后/g) || []).length,
  okxBanner: okxDrawer.includes("实时溢价时间戳距今 90.0s"),
  okxStaleCount: (okxDrawer.match(/溢价滞后/g) || []).length,
};
"""
        bn_res = run_app_scenario("", act_banner)["extra"]
        self.assertEqual(bn_res["asterStaleCount"], 1)
        self.assertTrue(bn_res["okxBanner"])
        self.assertEqual(bn_res["okxStaleCount"], 1)

        # 7. Audit R2 MEDIUM #1: isAwaitingDataOnly retry returning fallback_default 8h MUST NOT pull old -8% klines or clear tracker
        act_awfb = """
const start = 1797854400000, end = start + 3600000;
let now = start + 2000, piCalls = 0, fiCalls = 0;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: now });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "AWFBUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) {
    fiCalls++;
    if (fiCalls === 2) return mk([]); // transient missing -> fallback_default 8h must be rejected!
    return mk([{ symbol: "AWFBUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  }
  if (url.includes("premiumIndex?")) { piCalls++; return mk({ nextFundingTime: end, interestRate: "0.0001", time: now }); }
  if (url.includes("premiumIndexKlines?")) {
    if (piCalls === 1) return mk([]);
    const reqStart = Number(url.match(/startTime=(\\d+)/)[1]);
    const rows = [];
    for (let t = reqStart; t <= now && t < end; t += 60000) rows.push([t, 0, 0, 0, t < start ? -0.08 : 0, 0, t + 59999]);
    return mk(rows);
  }
  return mk([]);
};
getEl("symbol-input").value = "AWFB";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
const s1 = { piCalls, fiCalls, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent };
now = start + 7000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const s2 = { piCalls, fiCalls, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent };
now = start + 17000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
const s3 = { piCalls, fiCalls, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent };
now = start + 62000;
for (const it of INTERVALS) if (it.ms === 1000) it.fn();
for (let i = 0; i < 30; i++) await tick();
globalThis.__extra = { s1, s2, s3, finalPi: piCalls };
"""
        aw = run_app_scenario("", act_awfb)["extra"]
        self.assertIn("等待新周期行情", aw["s1"]["row"])
        self.assertEqual(aw["s1"]["kpi"], "0")
        self.assertIn("周期参数同步中", aw["s2"]["row"])
        self.assertEqual(aw["s2"]["kpi"], "0")
        self.assertNotIn("-2.0000%", aw["s2"]["row"])
        self.assertIn("1h · ", aw["s3"]["row"])
        self.assertIn("预测 +0.0013%", aw["s3"]["row"])
        self.assertEqual(aw["s3"]["kpi"], "0")
        self.assertEqual(aw["finalPi"], 3)

        # 8. Audit R2 LOW #1: drawer hides stale-premium banner during period_syncing
        act_okx_sync_stale = """
const end = 1798614000000, now = end - 120000;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(now) }] });
  if (url.includes("okx.com/api/v5/public/funding-rate?")) return mk({ code: "0", data: [{ instId: "OST-USDT-SWAP", fundingTime: String(end + 3600000), prevFundingTime: String(end), nextFundingTime: String(end + 7200000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", method: "current_period", formulaType: "withRate", ts: String(now - 90000) }] });
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: [] });
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "OST";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 30; i++) await tick();
getEl("matrix-body").children[3].dispatch("click");
await tick();
globalThis.__extra = { row: getEl("matrix-body").children[3].textContent, drawer: getEl("matrix-body").children[4].textContent };
"""
        os_out = run_app_scenario("", act_okx_sync_stale)["extra"]
        self.assertIn("周期参数同步中", os_out["row"])
        self.assertNotIn("溢价滞后", os_out["row"])
        self.assertNotIn("溢价滞后", os_out["drawer"])


class TestRound5RegressionSuite(unittest.TestCase):
    def test_r5_1_unified_period_validation_all_entries(self) -> None:
        """P0: cold/coldCorrect/coldMissing/click/submit/auto/early/sleepHistory/sleepMissing, source downgrade, stale regression, grid mismatch."""
        js_unit = """
const T = 1797854400000, H = 3600000;
const out = {
  sameEndParamChange: validatePeriodConsistency({
    tStartMs: T - H, tEndMs: T, intervalHours: 1, exchangeNowMs: T - 10000,
    previousFundingTime: T, previousIntervalHours: 4, previousTStartMs: T - 4 * H, previousTEndMs: T,
    previousIntervalSource: "fundingInfo", intervalSource: "fundingInfo",
    allowSameEnd: true, requireReliableIntervalSource: true,
  }),
  sourceDowngradeSameEnd: validatePeriodConsistency({
    tStartMs: T - 4 * H, tEndMs: T, intervalHours: 4, exchangeNowMs: T - 10000,
    previousFundingTime: T, previousIntervalHours: 4, previousTStartMs: T - 4 * H, previousTEndMs: T,
    previousIntervalSource: "fundingInfo", intervalSource: "fallback_default",
    allowSameEnd: true, requireReliableIntervalSource: false,
  }),
  staleRegression: validatePeriodConsistency({
    tStartMs: T - 4 * H, tEndMs: T, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: T + H, previousIntervalHours: 1, previousTStartMs: T, previousTEndMs: T + H,
    previousIntervalSource: "fundingInfo", intervalSource: "fundingInfo",
    allowSameEnd: true, requireReliableIntervalSource: true,
  }),
  coldMismatch: validatePeriodConsistency({
    tStartMs: T - 3 * H, tEndMs: T + H, intervalHours: 4, exchangeNowMs: T + 1000,
    previousFundingTime: null, latestSettledTimeMs: T + 1, latestSettledStatus: "ok",
    intervalSource: "fundingInfo", requireReliableIntervalSource: true,
  }),
  coldMatch: validatePeriodConsistency({
    tStartMs: T, tEndMs: T + H, intervalHours: 1, exchangeNowMs: T + 1000,
    previousFundingTime: null, latestSettledTimeMs: T + 1, latestSettledStatus: "ok",
    intervalSource: "fundingInfo", requireReliableIntervalSource: true,
  }),
  multiPeriodGridMismatch: validatePeriodConsistency({
    tStartMs: T + 7 * H, tEndMs: T + 11 * H, intervalHours: 4, exchangeNowMs: T + 10 * H + 1000,
    previousFundingTime: T, latestSettledTimeMs: null, latestSettledStatus: "error",
    intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
  multiPeriodHistory503Aligned: validatePeriodConsistency({
    tStartMs: T + 8 * H, tEndMs: T + 12 * H, intervalHours: 4, exchangeNowMs: T + 10 * H + 1000,
    previousFundingTime: T, latestSettledTimeMs: null, latestSettledStatus: "error",
    intervalSource: "fundingInfo", requireReliableIntervalSource: true, requireActiveWindow: true,
  }),
};
emit(out);
"""
        u = run_js_harness(js_unit)
        self.assertFalse(u["sameEndParamChange"]["valid"])
        self.assertEqual(u["sameEndParamChange"]["code"], "period_param_changed_same_end")
        self.assertFalse(u["sourceDowngradeSameEnd"]["valid"])
        self.assertEqual(u["sourceDowngradeSameEnd"]["code"], "unreliable_interval_source")
        self.assertFalse(u["staleRegression"]["valid"])
        self.assertEqual(u["staleRegression"]["code"], "stale_period_regression")
        self.assertFalse(u["coldMismatch"]["valid"])
        self.assertEqual(u["coldMismatch"]["code"], "latest_settlement_mismatch")
        self.assertTrue(u["coldMatch"]["valid"])
        self.assertFalse(u["multiPeriodGridMismatch"]["valid"])
        self.assertEqual(u["multiPeriodGridMismatch"]["code"], "multi_period_grid_mismatch")
        self.assertFalse(u["multiPeriodHistory503Aligned"]["valid"])
        self.assertEqual(u["multiPeriodHistory503Aligned"]["code"], "settlement_history_unavailable")

        # End-to-end matrix matching all P0 entry triggers
        def run_trigger(scenario: str) -> list:
            action = r"""
const T = 1797854400000, H = 3600000, scenario = "CASE";
const isSleep = scenario.startsWith("sleep"), isCold = scenario.startsWith("cold");
let dt = isCold ? 1000 : scenario === "auto" ? -29800 : -55000, nfi = 0, npi = 0;
Date.now = () => T + dt;
const capture = [];
const turn = async () => { for (let i = 0; i < 40; i++) await tick(); };
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) {
    nfi++;
    let h = dt < 5000 ? 4 : 1;
    if (scenario === "coldCorrect") h = 1;
    if (scenario === "coldMissing" && dt < 5000) return mk([]);
    if (scenario === "early") h = dt < -11000 ? 4 : 1;
    if (isSleep) h = dt < 36005000 ? 4 : 1;
    return mk([{ symbol: "BTWUSDT", fundingIntervalHours: h, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  }
  const next = dt < 0 ? T : T + (isSleep ? 11 : 1) * H;
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: next, interestRate: ".0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    const rows = [];
    for (let t = Number(url.match(/startTime=(\d+)/)[1]); t <= Date.now() && t < next; t += 60000) {
      let p = t < (isSleep ? T + 10 * H : T) ? -0.08 : 0;
      if (scenario === "early" && t >= T - H) p = 0;
      rows.push([t, p, p, p, p, 0, t + 59999]);
    }
    return mk(rows);
  }
  if (url.includes("fundingRate?")) {
    if (scenario === "sleepMissing" && dt >= 0) return { ok: false, status: 503, headers: { get() { return null; } }, async json() { return {}; } };
    return mk([{ fundingTime: T + (isSleep ? 10 : 0) * H + 1, fundingRate: "-.02" }]);
  }
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
await turn();
const rec = () => capture.push({ dt, npi, nfi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
rec();
if (scenario === "auto") { const a = getEl("auto-refresh-toggle"); a.checked = true; a.dispatch("change"); }
const steps = scenario === "auto"
  ? [...Array.from({ length: 12 }, (_, i) => 200 + 30000 * i), ...Array.from({ length: 60 }, (_, i) => -29050 + 1000 * i)].filter((t) => t <= 330200).sort((a, b) => a - b)
  : isSleep ? [36001000, 36007000, 36017000, 36180000]
  : scenario === "early" ? [-10000, -5000, 1000, 7000, 17000, 180000]
  : isCold ? [7000, 17000, 62000, 180000]
  : [200, 1000, 2000, 7000, 17000, 62000, 180000];
for (const w of steps) {
  dt = w;
  if ((scenario === "click" && dt === 200) || (scenario === "early" && dt === -10000)) getEl("refresh-btn").dispatch("click");
  else if (scenario === "submit" && dt === 200) getEl("search-form").dispatch("submit");
  else if (scenario === "auto" && dt % 30000 === 200) { for (const it of INTERVALS) if (it.ms === 30000) it.fn(); }
  else { for (const it of INTERVALS) if (it.ms === 1000) it.fn(); }
  await turn();
  if (scenario !== "auto" || capture.at(-1)?.npi !== npi) rec();
}
globalThis.__extra = capture;
""".replace("CASE", scenario)
            return run_app_scenario("", action)["extra"]

        for name in ("cold", "coldCorrect", "coldMissing", "click", "submit", "auto", "sleepHistory", "sleepMissing"):
            samples = run_trigger(name)
            for s in samples:
                if s["dt"] >= 0:
                    self.assertEqual(s["kpi"], "0", f"{name} dt={s['dt']}")
                    self.assertNotIn("180/240", s["row"], f"{name} dt={s['dt']}")
                    self.assertNotIn("预测 -2.0000%", s["row"], f"{name} dt={s['dt']}")
            self.assertIn("1h ·", samples[-1]["row"], name)
            self.assertIn("预测 +", samples[-1]["row"], name)
            if name == "sleepMissing":
                self.assertIn("历史核验降级", samples[-1]["row"])
        early_samples = run_trigger("early")
        self.assertIn("周期参数同步中", early_samples[1]["row"])
        self.assertNotIn("1h ·", early_samples[1]["row"])
        self.assertIn("周期参数同步中", early_samples[2]["row"])
        self.assertNotIn("已过期", early_samples[2]["row"])
        self.assertIn("1h ·", early_samples[-1]["row"])
        self.assertIn("预测 +0.0013%", early_samples[-1]["row"])

    def test_r5_2_okx_candidate_selection_and_cross_venue_audit(self) -> None:
        """P1: OKX firstOld/firstFresh/firstOldHistory/midSevere/midFreshHistory/midStaleSame/midControl/midEmpty + severely stale pause + scenario + Bitget stale proxy ticker."""
        def run_okx_case(scenario: str) -> list:
            js = r"""
const T = 1798617600000, H = 3600000, scenario = "CASE", startAt3 = scenario.startsWith("mid");
const startDt = scenario === "midBothSeverelyStale" ? 361000 : startAt3 ? 211000 : 10000;
let dt = startDt;
Date.now = () => T + dt;
const capture = [];
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return { code: "0", data: d }; } });
  if (!url.includes("okx.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk([{ ts: Date.now() }]);
  if (url.includes("funding-rate?")) {
    const stale = ["firstOld", "firstOldHistory", "midSevere", "midEmpty", "midFreshHistory", "midStaleSame", "midBothSeverelyStale"].includes(scenario);
    const stamp = stale && dt <= startDt
      ? (scenario === "midStaleSame" ? T + 9000 : scenario === "midBothSeverelyStale" ? T + 1000 : T - 20000)
      : Date.now() - 1000;
    return mk([{
      instId: "BTC-USDT-SWAP", fundingTime: T + 8 * H, prevFundingTime: T, nextFundingTime: T + 16 * H,
      interestRate: ".0001", minFundingRate: "-.00375", maxFundingRate: ".00375",
      premium: stamp < T || (["midStaleSame", "midBothSeverelyStale"].includes(scenario) && dt === startDt) ? ".005" : "0",
      formulaType: "withRate", method: "current_period", fundingRate: ".0001", ts: stamp,
    }]);
  }
  if (url.includes("premium-history?")) {
    if (scenario === "firstOldHistory") return mk([{ ts: T - 20000, premium: ".005" }]);
    if (!startAt3 || scenario === "midEmpty") return mk([]);
    if (scenario === "midBothSeverelyStale") {
      // 4/5 bars closed (coverage 80%, trailingMissing=1 <= 2 -> dataSufficient=true), latest ts T+180s is 181s old (severely stale!)
      return mk([0, 60000, 120000, 180000].map((x) => ({ ts: T + x, premium: "0" })).reverse());
    }
    const rows = [0, 60000, 120000].map((x) => ({ ts: T + x, premium: "0" }));
    if (["midFreshHistory", "midStaleSame"].includes(scenario)) rows.push({ ts: Date.now() - 3000, premium: "0" });
    return mk(rows.reverse());
  }
  if (url.includes("mark-price-candles") || url.includes("index-candles")) return mk([]);
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BTC";
getEl("search-form").dispatch("submit");
for (const e of [0, 6000]) {
  dt = startDt + e;
  if (e) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  const row = getEl("matrix-body").children[3];
  if (!e) row.dispatch("click");
  await tick();
  const rec = { dt, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[3].textContent, drawer: getEl("matrix-body").children[4].textContent };
  if (scenario === "midBothSeverelyStale" && !e) {
    getEl("scenario-input").value = "0";
    getEl("scenario-input").dispatch("input");
    await tick();
    rec.simRow = getEl("matrix-body").children[3].textContent;
  }
  capture.push(rec);
}
globalThis.__extra = capture;
""".replace("CASE", scenario)
            return run_app_scenario("", js)["extra"]

        for name in ("firstOld", "firstOldHistory", "midEmpty"):
            c = run_okx_case(name)
            self.assertEqual(c[0]["kpi"], "0", name)
            self.assertIn("等待新周期行情", c[0]["row"], name)
            self.assertNotIn("+0.3750%", c[0]["row"], name)
        ff = run_okx_case("firstFresh")
        self.assertIn("预测 +0.0100%", ff[0]["row"])
        self.assertIn("接口返回时间", ff[0]["drawer"])
        ms = run_okx_case("midSevere")
        self.assertEqual(ms[0]["kpi"], "0")
        self.assertIn("溢价滞后", ms[0]["row"])
        self.assertNotIn("+0.3750%", ms[0]["row"])
        self.assertIn("采样生成时间", ms[0]["drawer"])
        mf = run_okx_case("midFreshHistory")
        self.assertIn("预测 +0.0100%", mf[0]["row"])
        self.assertIn("正常", mf[0]["row"])
        mss = run_okx_case("midStaleSame")
        self.assertIn("预测 +0.0100%", mss[0]["row"])
        self.assertNotIn("按当前溢价预计正满", mss[0]["row"])
        self.assertIn("采样生成时间", mss[0]["drawer"])
        mc = run_okx_case("midControl")
        self.assertIn("预测 +0.0100%", mc[0]["row"])
        self.assertIn("接口返回时间", mc[0]["drawer"])
        mb = run_okx_case("midBothSeverelyStale")
        self.assertEqual(mb[0]["kpi"], "0")
        self.assertIn("数据不足", mb[0]["row"])
        self.assertIn("严重过期", mb[0]["drawer"])
        # Scenario simulation remains available when history is valid even though live quote is severely stale.
        self.assertIn("推演 +0.0100%", mb[0]["simRow"])

        # Cross-venue audit: Bitget fallback ticker with ts < tStartMs must NOT leak stale proxy pNow.
        js_bg = """
const start = 1798610400000, end = start + 3600000, now = start + 10000;
Date.now = () => now;
const mk = (d) => makeResp(d, 200);
invalidateExchangeCache();
globalThis.fetch = async (url) => {
  if (url.includes("/contracts?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal", fundInterval: "1" }] });
  if (url.includes("/current-fund-rate?")) return mk({ requestTime: now, code: "00000", data: [{ symbol: "BTCUSDT", fundingRateInterval: "1", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02" }] });
  if (url.includes("/ticker?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", markPrice: "120", indexPrice: "100", ts: String(start - 5000) }] });
  if (url.includes("/v3/market/candles")) return makeResp({}, 500);
  if (url.includes("history-mark-candles") || url.includes("history-index-candles")) return mk({ code: "00000", data: [] });
  return mk({ code: "00000", data: [] });
};
const bg = await fetchExchange("bitget", "BTC");
emit({ pNowIsNaN: Number.isNaN(bg.pNow), awaiting: bg.awaitingPeriodData, isProxy: bg.isProxy });
"""
        bg_out = run_js_harness(js_bg)
        self.assertTrue(bg_out["pNowIsNaN"])
        self.assertTrue(bg_out["awaiting"])
        self.assertTrue(bg_out["isProxy"])

    def test_r5_3_partial_data_recovery_retains_retry(self) -> None:
        """P1: lateData partial recovery at T+66s keeps final retry without resetting attempts and recovers at T+126s."""
        def run_late(scenario: str) -> list:
            js = r"""
const T = 1797854400000, H = 3600000, scenario = "CASE";
let dt = -55000, npi = 0;
Date.now = () => T + dt;
const out = [];
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "BTWUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "BTWUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  const next = dt < 0 ? T : T + H;
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: next, interestRate: ".0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    if (dt > 0 && scenario.startsWith("late") && dt < 65000) return mk([]);
    const a = [];
    for (let t = Number(url.match(/startTime=(\d+)/)[1]); t <= Date.now() && t < next; t += 60000) {
      if (scenario !== "lateControl" && scenario.startsWith("late") && dt >= 65000 && dt < 70000 && t === T) continue;
      if (scenario === "priorOnly" && dt >= 0 && dt < 5000) continue;
      a.push([t, 0, 0, 0, t < T ? -0.08 : 0, 0, t + 59999]);
    }
    return mk(a);
  }
  if (url.includes("fundingRate?")) return mk([{ fundingTime: T + 1, fundingRate: "-.02" }]);
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "BTW";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
for (const w of [1000, 6000, 16000, 36000, 66000, 126000, 180000]) {
  dt = w;
  if (scenario === "lateManual" && dt === 126000) getEl("refresh-btn").dispatch("click");
  else for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  out.push({ dt, npi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = out;
""".replace("CASE", scenario)
            return run_app_scenario("", js)["extra"]

        ld = {x["dt"]: x for x in run_late("lateData")}
        self.assertIn("数据不足", ld[66000]["row"])
        self.assertEqual(ld[66000]["npi"], 6)
        self.assertEqual(ld[126000]["npi"], 7)  # final remaining retry fired automatically (NOT reset!)
        self.assertIn("1h ·", ld[126000]["row"])
        self.assertIn("预测 +0.0013%", ld[126000]["row"])
        self.assertEqual(ld[180000]["npi"], 7)  # stopped cleanly after recovery

        lc = {x["dt"]: x for x in run_late("lateControl")}
        self.assertIn("预测 +0.0013%", lc[66000]["row"])
        self.assertEqual(lc[180000]["npi"], 6)

        lm = {x["dt"]: x for x in run_late("lateManual")}
        self.assertIn("预测 +0.0013%", lm[126000]["row"])

        po = {x["dt"]: x for x in run_late("priorOnly")}
        self.assertIn("等待新周期行情", po[1000]["row"])
        self.assertIn("预测 +0.0013%", po[6000]["row"])

    def test_r5_4_bar_timestamp_and_close_time_16_cases(self) -> None:
        """P2: 16 K-line timestamp/close-time validation cases + end-to-end badClose=0."""
        js = """
const T = 1797854400000, M = 60000;
const run = (samples, nowMs, opts = {}) => computeWeightedPremiumState(samples, 1, { tStartMs: T, nowMs, ...opts });
const cases = {
  c01_zero: run([{ ts: T, closeTimeMs: 0, p: 0.01 }], T + 200),
  c02_null: run([{ ts: T, closeTimeMs: null, p: 0.01 }], T + 200),
  c03_empty: run([{ ts: T, closeTimeMs: "", p: 0.01 }], T + 200),
  c04_nan: run([{ ts: T, closeTimeMs: NaN, p: 0.01 }], T + 200),
  c05_neg: run([{ ts: T, closeTimeMs: -1000, p: 0.01 }], T + 200),
  c06_ltOpen: run([{ ts: T, closeTimeMs: T - 1, p: 0.01 }], T + 200),
  c07_tooLate: run([{ ts: T, closeTimeMs: T + 120000, p: 0.01 }], T + 60000),
  c07b_plus60001: run([{ ts: T, closeTimeMs: T + 60001, p: 0.01 }], T + 60000),
  c08_secUnitsClose: run([{ ts: T, closeTimeMs: Math.floor(T / 1000) + 59, p: 0.01 }], T + 200),
  c08b_secUnitsTs: run([{ ts: Math.floor(T / 1000), closeTimeMs: Math.floor(T / 1000) + 59, p: 0.01 }], T + 200),
  c09_59999_before: run([{ ts: T, closeTimeMs: T + 59999, p: 0.01 }], T + 59998),
  c09_59999_at: run([{ ts: T, closeTimeMs: T + 59999, p: 0.01 }], T + 59999),
  c10_60000_before: run([{ ts: T, closeTimeMs: T + 60000, p: 0.01 }], T + 59999),
  c10_60000_at: run([{ ts: T, closeTimeMs: T + 60000, p: 0.01 }], T + 60000),
  c11_confirmedFalse: run([{ ts: T, closeTimeMs: T + 59999, confirmed: false, p: 0.01 }], T + 120000),
  c12_futureUnstarted: run([{ ts: T + M, closeTimeMs: T + 2 * M - 1, p: 0.05 }], T + 30000),
  c13_startedUnclosed: run([{ ts: T, closeTimeMs: T + 59999, p: 0.02 }], T + 30000),
  c14_settleBefore: run([{ ts: T + 59 * M, closeTimeMs: T + 60 * M, p: 0.01 }], T + 60 * M - 1),
  c14_settleAfter: run([{ ts: T + 59 * M, closeTimeMs: T + 60 * M, p: 0.01 }], T + 60 * M),
  c15_gateCloseBefore: run([{ ts: T + M, p: 0.01 }, { ts: T + 2 * M, p: 0.09 }], T + 30000, { windowMode: "end_inclusive", sampleTimeKind: "bar_close" }),
  c15_gateCloseAt: run([{ ts: T + M, p: 0.01 }], T + M, { windowMode: "end_inclusive", sampleTimeKind: "bar_close" }),
  c16_okxSampleTs: run([{ ts: T + 1000, p: 0.01 }, { ts: T + 45000, p: 0.02 }], T + 30000, { windowMode: "start_inclusive", sampleTimeKind: "sample_ts" }),
};
const summary = Object.fromEntries(Object.entries(cases).map(([k, v]) => [k, {
  obs: v.observedCount, prov: v.provisionalPremium, provTs: v.provisionalTs,
  invalidClose: v.invalidCloseTimeCount, invalidTs: v.invalidTimestampCount,
}]));
emit(summary);
"""
        s = run_js_harness(js)
        for k in ("c01_zero", "c02_null", "c03_empty", "c04_nan", "c05_neg", "c06_ltOpen", "c08_secUnitsClose"):
            self.assertEqual(s[k]["obs"], 0, k)
            self.assertEqual(s[k]["invalidClose"], 1, k)
            self.assertEqual(s[k]["prov"], 0.01, k)
        for k in ("c07_tooLate", "c07b_plus60001"):
            self.assertEqual(s[k]["obs"], 1, k)  # fell back to canonical T + 60000
            self.assertEqual(s[k]["invalidClose"], 1, k)
        self.assertEqual(s["c08b_secUnitsTs"]["obs"], 0)
        self.assertEqual(s["c08b_secUnitsTs"]["invalidTs"], 1)
        self.assertEqual(s["c09_59999_before"]["obs"], 0)
        self.assertEqual(s["c09_59999_at"]["obs"], 1)
        self.assertEqual(s["c09_59999_at"]["invalidClose"], 0)
        self.assertEqual(s["c10_60000_before"]["obs"], 0)
        self.assertEqual(s["c10_60000_at"]["obs"], 1)
        self.assertEqual(s["c10_60000_at"]["invalidClose"], 0)
        self.assertEqual(s["c11_confirmedFalse"]["obs"], 0)
        self.assertEqual(s["c11_confirmedFalse"]["prov"], 0.01)
        self.assertEqual(s["c12_futureUnstarted"]["obs"], 0)
        self.assertIsNone(s["c12_futureUnstarted"]["prov"])
        self.assertEqual(s["c13_startedUnclosed"]["obs"], 0)
        self.assertEqual(s["c13_startedUnclosed"]["prov"], 0.02)
        self.assertEqual(s["c14_settleBefore"]["obs"], 0)
        self.assertEqual(s["c14_settleAfter"]["obs"], 1)
        self.assertEqual(s["c15_gateCloseBefore"]["obs"], 0)
        self.assertEqual(s["c15_gateCloseBefore"]["prov"], 0.01)  # T+2M future bar excluded!
        self.assertEqual(s["c15_gateCloseAt"]["obs"], 1)
        self.assertEqual(s["c16_okxSampleTs"]["obs"], 0)
        self.assertEqual(s["c16_okxSampleTs"]["prov"], 0.01)  # T+45s future sample excluded!

    def test_r5_5_audit_r1_medium_fixes_regression(self) -> None:
        """Audit R1 MEDIUM-1..4 + 4h->4h multi-period 503 retry-to-degrade regression tests."""
        # MEDIUM-1 & MEDIUM-3: twap_series at tEndMs uses bar_close (not bar_open), so 60th bar is kept on
        # Bybit/Binance(+60000)/Aster(+60000)/Gate-proxy/Bitget-proxy without leaking stale ticker premiums;
        # Bitget proxy rejects missing/malformed/seconds tk.ts.
        js_m1_m3 = """
const start = 1798610400000, end = start + 3600000, now = end + 5000;
Date.now = () => now;
const mk = (d) => makeResp(d, 200);
invalidateExchangeCache();
globalThis.fetch = async (url) => {
  if (url.includes("bybit.com") && url.includes("instruments-info")) return mk({ retCode: 0, result: { list: [{ symbol: "BTCUSDT", status: "Trading", contractType: "LinearPerpetual", quoteCoin: "USDT", fundingInterval: "60", upperFundingRate: "0.02", lowerFundingRate: "-0.02" }] } });
  if (url.includes("bybit.com") && url.includes("tickers")) return mk({ time: now, retCode: 0, result: { list: [{ symbol: "BTCUSDT", nextFundingTime: String(end) }] } });
  if (url.includes("bybit.com") && url.includes("premium-index-price-kline")) return mk({ retCode: 0, result: { list: Array.from({ length: 60 }, (_, i) => [String(start + i * 60000), "0", "0", "0", "0.004"]).reverse() } });
  if (url.includes("bybit.com") && url.includes("funding/history")) return mk({ retCode: 0, result: { list: [] } });
  if (url.includes("fapi.binance.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("fapi.binance.com/fapi/v1/exchangeInfo")) return mk({ symbols: [{ symbol: "BTCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fapi.binance.com/fapi/v1/fundingInfo")) return mk([{ symbol: "BTCUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: "0.02", adjustedFundingRateFloor: "-0.02" }]);
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0.0001", time: now });
  if (url.includes("fapi.binance.com/fapi/v1/premiumIndexKlines")) return mk(Array.from({ length: 60 }, (_, i) => [start + i * 60000, "0", "0", "0", "0.003", "0", start + (i + 1) * 60000]));
  if (url.includes("fapi.binance.com/fapi/v1/fundingRate?")) return mk([]);
  if (url.includes("fapi.asterdex.com/fapi/v1/time")) return mk({ serverTime: now });
  if (url.includes("fapi.asterdex.com/fapi/v1/exchangeInfo")) return mk({ symbols: [{ symbol: "BTCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fapi.asterdex.com/fapi/v1/fundingInfo")) return mk([{ symbol: "BTCUSDT", fundingIntervalHours: 1, fundingFeeCap: 0.02, fundingFeeFloor: -0.02 }]);
  if (url.includes("fapi.asterdex.com/fapi/v1/premiumIndex?")) return mk({ nextFundingTime: end, interestRate: "0.0001", time: now });
  if (url.includes("fapi.asterdex.com/fapi/v1/premiumIndexKlines")) return mk(Array.from({ length: 60 }, (_, i) => [start + i * 60000, "0", "0", "0", "0.002", "0", start + (i + 1) * 60000]));
  if (url.includes("fapi.asterdex.com/fapi/v1/fundingRate?")) return mk([]);
  if (url.includes("gateio.ws") && url.endsWith("/contracts")) return mk([{ name: "BTC_USDT", status: "trading" }]);
  if (url.includes("gateio.ws") && url.endsWith("/BTC_USDT")) return mk({ name: "BTC_USDT", funding_interval: 3600, funding_next_apply: end / 1000, funding_rate_limit: 0.02, interest_rate: "0.0003", mark_price: "150", index_price: "100" });
  if (url.includes("gateio.ws") && url.includes("premium_index")) return makeResp({}, 500);
  if (url.includes("gateio.ws") && url.includes("candlesticks")) return mk(Array.from({ length: 60 }, (_, i) => ({ t: Math.floor((start + i * 60000) / 1000), c: "100" })));
  if (url.includes("gateio.ws") && url.includes("funding_rate")) return mk([]);
  if (url.includes("bitget.com") && url.includes("/contracts?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal", fundInterval: "1" }] });
  if (url.includes("bitget.com") && url.includes("/current-fund-rate?")) return mk({ requestTime: now, code: "00000", data: [{ symbol: "BTCUSDT", fundingRateInterval: "1", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02" }] });
  if (url.includes("bitget.com") && url.includes("/ticker?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", markPrice: "150", indexPrice: "100", ts: String(start + 1000) }] });
  if (url.includes("bitget.com") && url.includes("/v3/market/candles")) return makeResp({}, 500);
  if (url.includes("bitget.com") && (url.includes("history-mark-candles") || url.includes("history-index-candles"))) return mk({ code: "00000", data: Array.from({ length: 60 }, (_, i) => [String(start + i * 60000), "100", "100", "100", "100"]) });
  if (url.includes("bitget.com") && url.includes("history-fund-rate")) return mk({ code: "00000", data: [] });
  return makeResp({}, 404);
};
const [by, bn, as, gt, bg] = await Promise.all([
  fetchExchange("bybit", "BTC"),
  fetchExchange("binance", "BTC"),
  fetchExchange("aster", "BTC"),
  fetchExchange("gate", "BTC"),
  fetchExchange("bitget", "BTC"),
]);
// Bitget bad tk.ts matrix when proxy candles are empty
const badTsCases = [undefined, null, "", "0", String(Math.floor(start / 1000)), "abc"];
const bgBadTs = [];
for (const badTs of badTsCases) {
  invalidateExchangeCache("bitget");
  globalThis.fetch = async (url) => {
    if (url.includes("/contracts?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal", fundInterval: "1" }] });
    if (url.includes("/current-fund-rate?")) return mk({ requestTime: now, code: "00000", data: [{ symbol: "BTCUSDT", fundingRateInterval: "1", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02" }] });
    if (url.includes("/ticker?")) {
      const row = { symbol: "BTCUSDT", markPrice: "120", indexPrice: "100" };
      if (badTs !== undefined) row.ts = badTs;
      return mk({ code: "00000", data: [row] });
    }
    if (url.includes("/v3/market/candles")) return makeResp({}, 500);
    return mk({ code: "00000", data: [] });
  };
  const r = await fetchExchange("bitget", "BTC");
  bgBadTs.push({ badTs: String(badTs), pNowIsNaN: Number.isNaN(r.pNow), src: r.pNowSource });
}
emit({ by, bn, as, gt, bg, bgBadTs });
"""
        m = run_js_harness(js_m1_m3)
        for key, expected_p in (("by", 0.004), ("bn", 0.003), ("as", 0.002), ("gt", 0.0), ("bg", 0.0)):
            self.assertAlmostEqual(m[key]["pNow"], expected_p, places=12, msg=key)
            self.assertEqual(m[key]["premiumTimestampKind"], "bar_close", key)
            self.assertEqual(m[key]["pNowSource"], "latest_confirmed", key)
        for item in m["bgBadTs"]:
            self.assertTrue(item["pNowIsNaN"], item["badTs"])
            self.assertEqual(item["src"], "unavailable", item["badTs"])

        # MEDIUM-2: Cold-start HTTP 503 on fundingRate schedules recovery tracker and resolves stale 4h -> 1h
        act_cold_503 = """
const T = 1797854400000, H = 3600000;
let dt = 1000, npi = 0;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "CLDUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "CLDUSDT", fundingIntervalHours: dt < 20000 ? 4 : 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: T + H, interestRate: ".0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    const rows = [];
    for (let t = Number(url.match(/startTime=(\\d+)/)[1]); t <= Date.now() && t < T + H; t += 60000) {
      rows.push([t, 0, 0, 0, t < T ? -0.08 : 0, 0, t + 59999]);
    }
    return mk(rows);
  }
  if (url.includes("fundingRate?")) {
    if (dt < 10000) return { ok: false, status: 503, headers: { get() { return null; } }, async json() { return {}; } };
    return mk([{ fundingTime: T + 1, fundingRate: "-.02" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "CLD";
getEl("search-form").dispatch("submit");
const trace = [];
for (const w of [1000, 6000, 16000, 36000, 66000]) {
  dt = w;
  if (w > 1000) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  trace.push({ dt, npi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        c503 = run_app_scenario("", act_cold_503)["extra"]
        self.assertEqual(c503[0]["kpi"], "0")
        self.assertIn("历史核验降级", c503[0]["row"])
        self.assertGreater(c503[-1]["npi"], 1)
        self.assertIn("1h ·", c503[-1]["row"])
        self.assertIn("预测 +0.0013%", c503[-1]["row"])
        self.assertEqual(c503[-1]["kpi"], "0")

        # MEDIUM-4: Stale older settled response (T - 1h, +1.5%) during rollover from T (-2%) MUST NOT overwrite lastSettled or render 已结算
        act_stale_settled = """
const T = 1797854400000, H = 3600000;
let dt = -55000;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "STSUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "STSUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) {
    const next = dt < 5000 ? T : dt < 12000 ? T - H : T + H;
    return mk({ nextFundingTime: next, interestRate: ".0001", time: Date.now() });
  }
  if (url.includes("premiumIndexKlines?")) {
    const rows = [];
    for (let t = Number(url.match(/startTime=(\\d+)/)[1]); t <= Date.now(); t += 60000) {
      if (t >= T + H) break;
      rows.push([t, 0, 0, 0, t < T ? -0.18 : 0, 0, t + 59999]);
    }
    return mk(rows);
  }
  if (url.includes("fundingRate?")) {
    if (dt >= 5000 && dt < 12000) return mk([{ fundingTime: T - H + 1, fundingRate: "0.015" }]);
    return mk([{ fundingTime: T + 1, fundingRate: "-0.02" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "STS";
getEl("search-form").dispatch("submit");
const trace = [];
for (const w of [-55000, 1000, 7000, 17000]) {
  dt = w;
  if (w > 0) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  trace.push({ dt, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        ss = {x["dt"]: x for x in run_app_scenario("", act_stale_settled)["extra"]}
        self.assertIn("已结算", ss[1000]["row"])
        self.assertIn("-2.0000%", ss[1000]["row"])
        self.assertIn("周期参数同步中", ss[7000]["row"])
        self.assertNotIn("+1.5000%", ss[7000]["row"])
        self.assertNotIn("已结算", ss[7000]["row"])
        self.assertEqual(ss[7000]["kpi"], "0")
        self.assertIn("1h ·", ss[17000]["row"])
        self.assertIn("上期实结 -2.0000%", ss[17000]["row"])

        # 4h -> 4h multi-period HTTP 503 retries 6 times then degrades cleanly to periodUnverified (kpi=0)
        act_4to4_503 = """
const T = 1797854400000, H = 3600000;
let dt = -55000, npi = 0;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "M53USDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "M53USDT", fundingIntervalHours: 4, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: dt < 0 ? T : T + 12 * H, interestRate: ".0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    const rows = [];
    const maxEnd = dt < 0 ? T : T + 12 * H;
    for (let t = Number(url.match(/startTime=(\\d+)/)[1]); t <= Date.now() && t < maxEnd; t += 60000) rows.push([t, 0, 0, 0, -0.08, 0, t + 59999]);
    return mk(rows);
  }
  if (url.includes("fundingRate?")) {
    if (dt >= 0) return { ok: false, status: 503, headers: { get() { return null; } }, async json() { return {}; } };
    return mk([]);
  }
  return mk([]);
};
getEl("symbol-input").value = "M53";
getEl("search-form").dispatch("submit");
const trace = [];
for (const w of [-55000, 36001000, 36007000, 36017000, 36037000, 36067000, 36127000]) {
  dt = w;
  if (w > 0) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  trace.push({ dt, npi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        m53 = run_app_scenario("", act_4to4_503)["extra"]
        self.assertIn("周期参数同步中", m53[1]["row"])
        self.assertEqual(m53[1]["kpi"], "0")
        self.assertIn("历史核验降级", m53[-1]["row"])
        self.assertEqual(m53[-1]["kpi"], "0")
        self.assertEqual(m53[-1]["npi"], 7)

    def test_r5_6_audit_r2_medium_fixes_regression(self) -> None:
        """Audit R2 fixes: settled tEndMs exemption, Gate native provisional bar close->start conversion, 503+empty recovery loop, stale_period_regression KPI & Bitget proxy tk.ts lag/end."""
        # 1. MEDIUM-1: legitimately settled tEndMs on cold start & pre-tick manual refresh must show 已结算 (NOT 周期参数同步中)
        act_settled_cold = """
const T = 1797854400000, H = 3600000;
let dt = 10000;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "STLCUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "STLCUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: T, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) return mk(Array.from({ length: 60 }, (_, i) => [T - H + i * 60000, 0, 0, 0, -0.18, 0, T - H + (i + 1) * 60000 - 1]));
  if (url.includes("fundingRate?")) return mk([{ fundingTime: T, fundingRate: "-0.02" }]);
  return mk([]);
};
getEl("symbol-input").value = "STLC";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
const coldRow = getEl("matrix-body").children[0].textContent;
const coldSub = getEl("kpi-capped-sub").textContent;
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
const refreshRow = getEl("matrix-body").children[0].textContent;
const refreshSub = getEl("kpi-capped-sub").textContent;
globalThis.__extra = { coldRow, coldSub, refreshRow, refreshSub };
"""
        sc = run_app_scenario("", act_settled_cold)["extra"]
        self.assertIn("已结算", sc["coldRow"])
        self.assertIn("-2.0000%", sc["coldRow"])
        self.assertNotIn("周期参数同步中", sc["coldRow"])
        self.assertIn("不含 1 所上期已结", sc["coldSub"])
        self.assertIn("已结算", sc["refreshRow"])
        self.assertNotIn("周期参数同步中", sc["refreshRow"])
        self.assertIn("不含 1 所上期已结", sc["refreshSub"])

        # Also pre-tick manual refresh after a saved trustedSnap for T
        act_settled_pretick = """
const T = 1797854400000, H = 3600000;
let dt = -50000;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "STLPUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "STLPUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: T, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) return mk(Array.from({ length: 60 }, (_, i) => [T - H + i * 60000, 0, 0, 0, -0.18, 0, T - H + (i + 1) * 60000 - 1]));
  if (url.includes("fundingRate?")) return mk(dt >= 0 ? [{ fundingTime: T, fundingRate: "-0.02" }] : []);
  return mk([]);
};
getEl("symbol-input").value = "STLP";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
dt = 10000;
// Manual refresh BEFORE tickCountdowns fires!
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
globalThis.__extra = { row: getEl("matrix-body").children[0].textContent, sub: getEl("kpi-capped-sub").textContent };
"""
        sp = run_app_scenario("", act_settled_pretick)["extra"]
        self.assertIn("已结算", sp["row"])
        self.assertNotIn("周期参数同步中", sp["row"])
        self.assertIn("不含 1 所上期已结", sp["sub"])

        # 2. MEDIUM-2 & LOW-2: Gate native provisional bars (k=0 and mid-cycle) + Bitget proxy tk.ts >= tEndMs / severely stale lag
        js_gate_bg = """
const start = 1798610400000, end = start + 3600000;
const mk = (d, httpDate) => makeResp(d, 200, httpDate ? { Date: httpDate } : {});
// Gate k=0 forming bar
let now = start + 30000;
Date.now = () => now;
invalidateExchangeCache("gate");
globalThis.fetch = async (url) => {
  if (url.endsWith("/contracts")) return mk([{ name: "BTC_USDT", status: "trading" }], new Date(now).toUTCString());
  if (url.endsWith("/BTC_USDT")) return mk({ name: "BTC_USDT", funding_interval: 3600, funding_next_apply: end / 1000, funding_rate_limit: 0.02, interest_rate: "0.0003" }, new Date(now).toUTCString());
  if (url.includes("premium_index")) return mk([{ t: Math.floor((start + 60000) / 1000), c: "0.004" }], new Date(now).toUTCString());
  return mk([]);
};
const gtK0 = await fetchExchange("gate", "BTC");
// Gate mid-cycle forming bar beats older closed bar
now = start + 90000;
invalidateExchangeCache("gate");
globalThis.fetch = async (url) => {
  if (url.endsWith("/contracts")) return mk([{ name: "BTC_USDT", status: "trading" }], new Date(now).toUTCString());
  if (url.endsWith("/BTC_USDT")) return mk({ name: "BTC_USDT", funding_interval: 3600, funding_next_apply: end / 1000, funding_rate_limit: 0.02, interest_rate: "0.0003" }, new Date(now).toUTCString());
  if (url.includes("premium_index")) return mk([{ t: Math.floor((start + 60000) / 1000), c: "0.001" }, { t: Math.floor((start + 120000) / 1000), c: "0.009" }], new Date(now).toUTCString());
  return mk([]);
};
const gtMid = await fetchExchange("gate", "BTC");
// Bitget proxy ticker severely stale (300s) rejected
now = start + 301000;
invalidateExchangeCache("bitget");
globalThis.fetch = async (url) => {
  if (url.includes("/contracts?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", quoteCoin: "USDT", symbolStatus: "normal", fundInterval: "1" }] });
  if (url.includes("/current-fund-rate?")) return mk({ requestTime: now, code: "00000", data: [{ symbol: "BTCUSDT", fundingRateInterval: "1", nextUpdate: end, minFundingRate: "-0.02", maxFundingRate: "0.02" }] });
  if (url.includes("/ticker?")) return mk({ code: "00000", data: [{ symbol: "BTCUSDT", markPrice: "120", indexPrice: "100", ts: String(start + 1000) }] });
  if (url.includes("/v3/market/candles")) return makeResp({}, 500);
  return mk({ code: "00000", data: [] });
};
const bgStale = await fetchExchange("bitget", "BTC");
emit({
  gtK0: { pNow: gtK0.pNow, await: gtK0.awaitingPeriodData, rec: gtK0.recoverableDataGap, src: gtK0.pNowSource },
  gtMid: { pNow: gtMid.pNow, src: gtMid.pNowSource },
  bgStale: { pNowIsNaN: Number.isNaN(bgStale.pNow), sevStale: bgStale.isPremiumSeverelyStale, lag: bgStale.premiumLagMs },
});
"""
        gb = run_js_harness(js_gate_bg)
        self.assertAlmostEqual(gb["gtK0"]["pNow"], 0.004, places=12)
        self.assertFalse(gb["gtK0"]["await"])
        self.assertFalse(gb["gtK0"]["rec"])
        self.assertEqual(gb["gtK0"]["src"], "live_provisional")
        self.assertAlmostEqual(gb["gtMid"]["pNow"], 0.009, places=12)
        self.assertEqual(gb["gtMid"]["src"], "live_provisional")
        self.assertTrue(gb["bgStale"]["pNowIsNaN"])
        self.assertTrue(gb["bgStale"]["sevStale"])
        self.assertEqual(gb["bgStale"]["lag"], 300000)

        # 3. MEDIUM-3: cold-start 503 + empty klines keeps 60s low-freq recovery after attempt 6 and recovers at t=246s
        act_cold_503_empty = """
const T = 1797854400000, H = 3600000;
let dt = 1000, npi = 0;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "CEUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "CEUSDT", fundingIntervalHours: dt < 200000 ? 4 : 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) { npi++; return mk({ nextFundingTime: T + H, interestRate: ".0001", time: Date.now() }); }
  if (url.includes("premiumIndexKlines?")) {
    if (dt < 200000) return mk([]);
    const rows = [];
    for (let t = Number(url.match(/startTime=(\\d+)/)[1]); t <= Date.now() && t < T + H; t += 60000) rows.push([t, 0, 0, 0, t < T ? -0.08 : 0, 0, t + 59999]);
    return mk(rows);
  }
  if (url.includes("fundingRate?")) {
    if (dt < 200000) return { ok: false, status: 503, headers: { get() { return null; } }, async json() { return {}; } };
    return mk([{ fundingTime: T + 1, fundingRate: "-.02" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "CE";
getEl("search-form").dispatch("submit");
const trace = [];
for (const w of [1000, 6000, 16000, 36000, 66000, 126000, 186000, 246000]) {
  dt = w;
  if (w > 1000) for (const it of INTERVALS) if (it.ms === 1000) it.fn();
  for (let i = 0; i < 40; i++) await tick();
  trace.push({ dt, npi, kpi: getEl("kpi-capped").textContent, row: getEl("matrix-body").children[0].textContent });
}
globalThis.__extra = trace;
"""
        ce = run_app_scenario("", act_cold_503_empty)["extra"]
        self.assertEqual(ce[-2]["npi"], 7)  # exhausted 6 fast retries at 186s
        self.assertEqual(ce[-1]["npi"], 8)  # 60s low-freq recovery STILL ran at 246s!
        self.assertIn("1h ·", ce[-1]["row"])
        self.assertIn("预测 +0.0013%", ce[-1]["row"])
        self.assertEqual(ce[-1]["kpi"], "0")

        # 4. LOW-1: stale_period_regression without activeTracker clears res.isSettled so KPI subtitle doesn't contradict
        act_stale_notracker = """
const T = 1797854400000, H = 3600000;
let dt = 10000, staleResp = false;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "SPRUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "SPRUSDT", fundingIntervalHours: 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: staleResp ? T : T + H, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) return mk([[staleResp ? T - H : T, 0, 0, 0, 0, 0, (staleResp ? T - H : T) + 59999]]);
  if (url.includes("fundingRate?")) return mk([{ fundingTime: T + 1, fundingRate: "0.015" }]);
  return mk([]);
};
getEl("symbol-input").value = "SPR";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
staleResp = true;
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
globalThis.__extra = { row: getEl("matrix-body").children[0].textContent, sub: getEl("kpi-capped-sub").textContent };
"""
        sr = run_app_scenario("", act_stale_notracker)["extra"]
        self.assertIn("周期参数同步中", sr["row"])
        self.assertNotIn("不含 1 所上期已结", sr["sub"])

    def test_r5_7_audit_r3_closure_fixes(self) -> None:
        """Audit R3 closed tickets: MEDIUM-1 (isAwaitingDataOnly past tEndMs), LOW-1 (isParamConflict settled cleanup), LOW-2 (drawer dedup)."""
        # 1. MEDIUM-1 (math.js): stale_period_regression & period_param_changed_same_end run before window_already_ended
        js_math = """
const T = 1797854400000, H = 3600000;
const base = {
  exchangeNowMs: T + 10000,
  previousTEndMs: T,
  previousTStartMs: T - 4 * H,
  previousIntervalHours: 4,
  previousIntervalSource: "fundingInfo",
  intervalSource: "fundingInfo",
  allowSameEnd: true,
  requireReliableIntervalSource: true,
  requireActiveWindow: true,
};
emit({
  sameEndParamChange: validatePeriodConsistency({ ...base, tStartMs: T - H, tEndMs: T, intervalHours: 1 }),
  staleRegression: validatePeriodConsistency({ ...base, tStartMs: T - 2 * H, tEndMs: T - H, intervalHours: 1 }),
  sameEndUnchanged: validatePeriodConsistency({ ...base, tStartMs: T - 4 * H, tEndMs: T, intervalHours: 4 }),
});
"""
        mr = run_js_harness(js_math)
        self.assertEqual(mr["sameEndParamChange"]["code"], "period_param_changed_same_end")
        self.assertEqual(mr["staleRegression"]["code"], "stale_period_regression")
        self.assertEqual(mr["sameEndUnchanged"]["code"], "window_already_ended")

        # 2. MEDIUM-1 (app.js): isAwaitingDataOnly tracker (previousFundingTime=null) past tEndMs rejects stale old settled period via trustedSnap.tEndMs
        act_awaiting_stale = """
const T = 1797854400000, H = 3600000;
let dt = -50000, mode = "await";
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "AWSTUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "AWSTUSDT", fundingIntervalHours: mode === "await" ? 4 : 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: mode === "stale" ? T - H : T, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) {
    if (mode === "await") return mk([]);
    const start = mode === "stale" ? T - 2 * H : T - H;
    return mk(Array.from({ length: 60 }, (_, i) => [start + i * 60000, 0, 0, 0, -0.05, 0, start + (i + 1) * 60000 - 1]));
  }
  if (url.includes("fundingRate?")) {
    if (mode === "stale") return mk([{ fundingTime: T - H, fundingRate: "-0.015" }]);
    if (mode === "same_end_changed") return mk([{ fundingTime: T, fundingRate: "-0.018" }]);
    return mk([{ fundingTime: T - 4 * H, fundingRate: "0.001" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "AWST";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
dt = 10000;
mode = "stale";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
const staleRow = getEl("matrix-body").children[0].textContent;
const staleSub = getEl("kpi-capped-sub").textContent;
getEl("matrix-body").children[0].dispatch("click");
await tick();
const staleDrawer = getEl("matrix-body").children[1].textContent;
globalThis.__extra = { staleRow, staleSub, staleDrawer };
"""
        aw_st = run_app_scenario("", act_awaiting_stale)["extra"]
        self.assertIn("周期参数同步中", aw_st["staleRow"])
        self.assertNotIn("已结算", aw_st["staleRow"])
        self.assertNotIn("不含 1 所上期已结", aw_st["staleSub"])
        self.assertIn("旧周期记录", aw_st["staleDrawer"])

        # 3. MEDIUM-1 + LOW-1 (app.js): isAwaitingDataOnly past tEndMs + same-end 4h->1h change with isSettled=true
        act_same_end_conflict = """
const T = 1797854400000, H = 3600000;
let dt = -50000, mode = "await";
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "SECFUSDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "SECFUSDT", fundingIntervalHours: mode === "await" ? 4 : 1, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: mode === "next" ? T + H : T, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) {
    if (mode === "await") return mk([]);
    const start = mode === "next" ? T : T - H;
    const len = mode === "next" ? 1 : 60;
    return mk(Array.from({ length: len }, (_, i) => [start + i * 60000, 0, 0, 0, -0.05, 0, start + (i + 1) * 60000 - 1]));
  }
  if (url.includes("fundingRate?")) {
    if (mode === "same_end_changed" || mode === "next") return mk([{ fundingTime: T, fundingRate: "-0.018" }]);
    return mk([{ fundingTime: T - 4 * H, fundingRate: "0.001" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "SECF";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
dt = 10000;
mode = "same_end_changed";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
const cfRow = getEl("matrix-body").children[0].textContent;
const cfSub = getEl("kpi-capped-sub").textContent;
getEl("matrix-body").children[0].dispatch("click");
await tick();
const cfDrawer = getEl("matrix-body").children[1].textContent;
// Advance to valid next period to verify conflicting -0.018 settled record was NOT persisted by canAcceptSettledRecord
dt = 65000;
mode = "next";
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
const nextRow = getEl("matrix-body").children[0].textContent;
globalThis.__extra = { cfRow, cfSub, cfDrawer, nextRow };
"""
        cf = run_app_scenario("", act_same_end_conflict)["extra"]
        self.assertIn("周期参数同步中", cf["cfRow"])
        self.assertNotIn("已结算", cf["cfRow"])
        self.assertNotIn("不含 1 所上期已结", cf["cfSub"])
        self.assertIn("结算时刻未变但周期参数或起点已变化", cf["cfDrawer"])
        self.assertNotIn("上一期已确认结算", cf["cfDrawer"])
        self.assertNotIn("-1.8000%", cf["nextRow"])

        # 4. LOW-1 (app.js): manual refresh before tEndMs (non-awaiting path) with same-end 4h->1h conflict also clears settled fields
        act_param_conflict_direct = """
const T = 1797854400000, H = 3600000;
let dt = -50000, flipped = false;
Date.now = () => T + dt;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (!url.includes("fapi.binance.com")) return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
  if (url.endsWith("/time")) return mk({ serverTime: Date.now() });
  if (url.includes("exchangeInfo")) return mk({ symbols: [{ symbol: "PCL1USDT", status: "TRADING", contractType: "PERPETUAL", quoteAsset: "USDT" }] });
  if (url.includes("fundingInfo")) return mk([{ symbol: "PCL1USDT", fundingIntervalHours: flipped ? 1 : 4, adjustedFundingRateCap: ".02", adjustedFundingRateFloor: "-.02" }]);
  if (url.includes("premiumIndex?")) return mk({ nextFundingTime: T, interestRate: ".0001", time: Date.now() });
  if (url.includes("premiumIndexKlines?")) {
    const start = flipped ? T - H : T - 4 * H;
    const len = flipped ? 60 : 239;
    return mk(Array.from({ length: len }, (_, i) => [start + i * 60000, 0, 0, 0, -0.02, 0, start + (i + 1) * 60000 - 1]));
  }
  if (url.includes("fundingRate?")) {
    return mk(flipped ? [{ fundingTime: T, fundingRate: "-0.019" }] : [{ fundingTime: T - 4 * H, fundingRate: "0.001" }]);
  }
  return mk([]);
};
getEl("symbol-input").value = "PCL1";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
dt = 10000;
flipped = true;
getEl("refresh-btn").dispatch("click");
for (let i = 0; i < 40; i++) await tick();
globalThis.__extra = { row: getEl("matrix-body").children[0].textContent, sub: getEl("kpi-capped-sub").textContent };
"""
        pc1 = run_app_scenario("", act_param_conflict_direct)["extra"]
        self.assertIn("周期参数同步中", pc1["row"])
        self.assertNotIn("不含 1 所上期已结", pc1["sub"])

        # 5. LOW-2 (app.js): OKX stale live premium drawer deduplicates "溢价数据滞后" note (no double banner)
        act_okx_dedup = """
const start = 1797854400000, end = start + 3600000;
const now = start + 30 * 60000 + 2000;
Date.now = () => now;
globalThis.fetch = async (url) => {
  const mk = (d) => ({ ok: true, status: 200, headers: { get() { return null; } }, async json() { return d; } });
  if (url.includes("okx.com/api/v5/public/time")) return mk({ code: "0", data: [{ ts: String(now) }] });
  if (url.includes("okx.com/api/v5/public/funding-rate?")) return mk({ code: "0", data: [{ instId: "OKDD-USDT-SWAP", fundingTime: String(end), prevFundingTime: String(start), nextFundingTime: String(end + 3600000), minFundingRate: "-0.01", maxFundingRate: "0.01", interestRate: "0.0001", premium: "0.001", method: "current_period", formulaType: "withRate", ts: String(now - 90000) }] });
  if (url.includes("okx.com/api/v5/public/premium-history")) return mk({ code: "0", data: Array.from({ length: 29 }, (_, i) => ({ ts: String(start + i * 60000 + 1000), premium: "0.001" })) });
  return { ok: false, status: 404, headers: { get() { return null; } }, async json() { return {}; } };
};
getEl("symbol-input").value = "OKDD";
getEl("search-form").dispatch("submit");
for (let i = 0; i < 40; i++) await tick();
const okxIdx = getEl("matrix-body").children.findIndex((r) => r.dataset && r.dataset.exchangeId === "okx");
getEl("matrix-body").children[okxIdx].dispatch("click");
await tick();
const okxDrawer = getEl("matrix-body").children[okxIdx + 1].textContent;
globalThis.__extra = {
  dataStaleCount: (okxDrawer.match(/溢价数据滞后/g) || []).length,
  staleCount: (okxDrawer.match(/溢价滞后/g) || []).length,
  hasBanner: okxDrawer.includes("实时溢价时间戳距今 90.0s"),
  rowText: getEl("matrix-body").children[okxIdx].textContent,
  drawer: okxDrawer,
};
"""
        od = run_app_scenario("", act_okx_dedup)["extra"]
        self.assertTrue(od["hasBanner"], od["drawer"])
        self.assertEqual(od["dataStaleCount"], 0, od["drawer"])
        self.assertEqual(od["staleCount"], 1, od["drawer"])


class TestStaticZeroBuildGuard(unittest.TestCase):
    def test_static_pages_layout_preserved(self) -> None:
        for rel in ("index.html", "styles.css", "js/math.js", "js/exchanges.js", "js/svg.js", "js/app.js"):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing static asset: {rel}")
        self.assertFalse((REPO_ROOT / "package.json").exists(), "Zero-build static repo must not add package.json")
        html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('type="module"', html)
        self.assertIn("./js/app.js?v=20261230-5", html)
        self.assertIn("./styles.css?v=20261230-5", html)
        app_js = (REPO_ROOT / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn('./math.js?v=20261230-5', app_js)
        self.assertIn('./exchanges.js?v=20261230-5', app_js)
        self.assertIn('./svg.js?v=20261230-5', app_js)
        exchanges_js = (REPO_ROOT / "js" / "exchanges.js").read_text(encoding="utf-8")
        self.assertIn('./math.js?v=20261230-5', exchanges_js)
        svg_js = (REPO_ROOT / "js" / "svg.js").read_text(encoding="utf-8")
        self.assertIn('./math.js?v=20261230-5', svg_js)
        self.assertNotIn("20261230-4", html + app_js + exchanges_js + svg_js)
        self.assertNotIn('symbol: "INIT"', app_js)
        self.assertNotIn('|| "INIT"', app_js)
        self.assertNotIn("大概率锁定", app_js)
        math_js = (REPO_ROOT / "js" / "math.js").read_text(encoding="utf-8")
        self.assertNotIn("大概率锁定", math_js)
        self.assertIn("var(--svg-grid)", svg_js)


if __name__ == "__main__":
    unittest.main()
