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


class TestStaticZeroBuildGuard(unittest.TestCase):
    def test_static_pages_layout_preserved(self) -> None:
        for rel in ("index.html", "styles.css", "js/math.js", "js/exchanges.js", "js/svg.js", "js/app.js"):
            self.assertTrue((REPO_ROOT / rel).is_file(), f"Missing static asset: {rel}")
        self.assertFalse((REPO_ROOT / "package.json").exists(), "Zero-build static repo must not add package.json")
        html = (REPO_ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('type="module"', html)
        self.assertIn("./js/app.js?v=20261230-3", html)
        self.assertIn("./styles.css?v=20261230-3", html)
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
