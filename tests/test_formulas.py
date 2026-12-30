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
    return makeResp({ code: "0", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.2", "0", "0", "0", "1"]] });
  }
  if (url.startsWith("https://www.okx.com/api/v5/market/index-candles?")) {
    return makeResp({ code: "0", data: [[String(INPUT.tStart4h), "0", "0", "0", "100.0", "0", "0", "0", "1"]] });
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
  if (url.includes("contract=mark_CAP_USDT")) return mk(Array.from({{ length: 60 }}, (_, i) => ({{ t: (tStart1h + (i + 1) * 60000) / 1000, c: "120" }})));
  if (url.includes("contract=index_CAP_USDT")) return mk(Array.from({{ length: 60 }}, (_, i) => ({{ t: (tStart1h + (i + 1) * 60000) / 1000, c: "100" }})));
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


class TestStaticZeroBuildGuard(unittest.TestCase):
    def test_static_pages_layout_preserved(self) -> None:
        for rel in ("index.html", "styles.css", "js/math.js", "js/exchanges.js", "js/svg.js", "js/app.js"):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing static asset: {rel}")
        self.assertFalse((REPO_ROOT / "package.json").exists(), "Zero-build static repo must not add package.json")
        html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('type="module"', html)
        self.assertIn("./js/app.js?v=20261230-2", html)
        self.assertIn("./styles.css?v=20261230-2", html)
        app_js = (REPO_ROOT / "js" / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('symbol: "INIT"', app_js)
        self.assertNotIn('|| "INIT"', app_js)
        self.assertNotIn("大概率锁定", app_js)
        math_js = (REPO_ROOT / "js" / "math.js").read_text(encoding="utf-8")
        self.assertNotIn("大概率锁定", math_js)
        svg_js = (REPO_ROOT / "js" / "svg.js").read_text(encoding="utf-8")
        self.assertIn("var(--svg-grid)", svg_js)


if __name__ == "__main__":
    unittest.main()
