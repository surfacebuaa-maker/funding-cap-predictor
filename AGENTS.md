# AGENTS.md — funding-cap-predictor

Public zero-build static web app (ES Modules + inline SVG on GitHub Pages, default branch `main`). No `package.json` or bundler is permitted (`tests/test_formulas.py:TestStaticZeroBuildGuard`).

## Layout
- `index.html`, `styles.css`: entry page and dark/light theme styles.
- `js/math.js`: pure formula core (zero DOM/network); `js/exchanges.js`: 7-exchange adapters; `js/svg.js`: inline chart (`renderPremiumSvg`); `js/app.js`: UI controller.
- `scripts/verify_formulas.py`: JS/Python parity checker and optional live probe; `tests/test_formulas.py`: offline unit tests.

## Theme, SVG & Cache-Busting Rules
- Define colors in `styles.css` under `:root` (dark default) and `:root[data-theme="light"]` (`localStorage` key `fcp_theme_v1`). Never hardcode fixed dark hex colors in UI or SVG; `js/svg.js` must consume CSS variables (`--svg-grid`, `--svg-border`, `--svg-zero`, `--svg-text`, etc.).
- When editing `styles.css`, `js/app.js`, `js/exchanges.js`, or `js/svg.js`, bump the `?v=` query strings in `index.html` and `js/app.js` imports.

## Formula & Exchange Invariants
- Keep `js/math.js` and `scripts/verify_formulas.py` mathematically identical (`< 1e-12` parity): `CLAMP_BAND = 0.0005`, `DEFAULT_INTEREST_8H = 0.0001`, `computeFundingFromPbar`, `computeCriticalPbars`, `solveRequiredRemainingPremium`.
- 6 exchanges (Binance, Bybit, Aster, OKX, Gate, Bitget): 1m linear time-weighted TWAP (`computeLinearTwapState`, forward-fill interior gaps).
- Hyperliquid: 1h 5s equal-weight SMA (`computeHyperliquidState`, `HL_SAMPLES = 720`, `HL_CAP_PBAR = 0.0405`, deadzone `pBarPast = HL_INTEREST_8H`).
- Binance / Aster: `lastFundingRate` is a rolling rate (`displayFundingRate` only) — never reverse-solve it; always recompute from 1m `premiumIndexKlines`.
- Bybit: `premium-index-price-kline` returns descending order — sort ascending by timestamp before TWAP.
- OKX: query `/api/v5/public/funding-rate?instId=${base}-USDT-SWAP` first; fall back to instruments catalog only when `isOkxMissingInstrument` is true (never on errors like `50011`). Strip `-SWAP` for `index-candles`; handle `method === "next_period"`.
- Gate: divide daily `interest_rate` by `3` for 8h. `normalizeBaseSymbol` must preserve uppercase `K` tickers (`KAS`, `KAT`, `KAVA`).

## Verification (required before commit/push, matches `.github/workflows/ci.yml`)
```bash
for f in js/*.js; do node --check "$f"; done
python3 -m py_compile scripts/verify_formulas.py tests/test_formulas.py
python3 scripts/verify_formulas.py --offline
python3 -m unittest discover -s tests -v
```

## Repo Hygiene & Deployment
- GitHub Pages deploys directly from `main` via repository settings; `.github/workflows/ci.yml` runs offline checks only.
- Public repository: never commit secrets, tokens, or private/non-public endpoint URLs.
