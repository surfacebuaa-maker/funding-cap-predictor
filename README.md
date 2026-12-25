# Funding Cap Predictor · 跨 7 大交易所资金费率满费率预测器

零构建纯静态前端工具，实时读取 7 家主流永续合约交易所的公开行情接口，计算当前资金费率周期内的**预测结算费率**，并反解剩余周期内触发**正/负满费率（Cap / Floor）**所需的临界溢价。

- **在线地址**：https://surfacebuaa-maker.github.io/funding-cap-predictor/
- **技术栈**：原生 HTML + CSS + ES Modules + 内联 SVG（零构建、零外部依赖、移动端自适应）

## 支持交易所与精度分级

| 交易所 | 精度分级 | 核心数据源 | 权重模型 |
| :--- | :--- | :--- | :--- |
| **Binance** | Tier 1 精确K线 | `fundingInfo` / `exchangeInfo` / `premiumIndex` / `premiumIndexKlines` | 1m 线性时间加权 TWAP |
| **Bybit** | Tier 1 精确K线 | `instruments-info` / `tickers` / `premium-index-price-kline` | 1m 线性时间加权 TWAP |
| **Aster** | Tier 1 精确K线 | `fundingInfo` / `exchangeInfo` / `premiumIndex` / `premiumIndexKlines` | 1m 线性时间加权 TWAP |
| **OKX** | Tier 2 Mark-Index | `funding-rate` / `mark-price-candles` / `index-candles`（不含 `-SWAP`） | 1m `(mark-index)/index` 线性 TWAP |
| **Gate** | Tier 2 Mark-Index | `contracts`（日利率 `/3`）/ `candlesticks` (`mark_`, `index_`) | 1m `(mark-index)/index` 线性 TWAP |
| **Bitget** | Tier 2 Mark-Index | `current-fund-rate` / `ticker` / `history-mark-candles` / `history-index-candles` | 1m `(mark-index)/index` 线性 TWAP |
| **Hyperliquid** | Tier 3 实时反推 | `POST /info` (`metaAndAssetCtxs`) | 5s 等权 SMA（`M=720`，上限 `±0.5%/h`） |

## 数学公式

除 Hyperliquid 使用等权 SMA 外，其余 6 所使用线性时间加权 TWAP（样本 `i = 1..M`，权重 `w_i = i`）：

- `W_tot = M × (M + 1) / 2`，`W_past = k × (k + 1) / 2`，`W_rem = W_tot - W_past`
- `S_past = Σ (i × P_i)`（`i = 1..k`）
- `P_bar(p) = (S_past + W_rem × p) / W_tot`
- `F(P_bar) = clamp((P_bar + clamp(I_8h - P_bar, -0.0005, +0.0005)) × (N / 8), F_min, F_max)`
- 满费率平均溢价临界线（常规 `F_max > I_8h×(N/8) > F_min`）：
  - `P_bar_upper* = F_max × (8 / N) + 0.0005`
  - `P_bar_lower* = F_min × (8 / N) - 0.0005`
- 剩余时间临界溢价：
  - `p_cap = (W_tot × P_bar_upper* - S_past) / W_rem`
  - `p_floor = (W_tot × P_bar_lower* - S_past) / W_rem`

### 已知边界处理

- **Binance / Aster**：盘中 `lastFundingRate` 为滚动窗口费率，仅作参考展示，严禁反推，均由 1m `premiumIndexKlines` 重算。
- **Bybit**：`premium-index-price-kline` 返回倒序，解析时强制按时间戳升序排列。
- **OKX**：`index-candles` 的 `instId` 为 `<BASE>-USDT`（无 `-SWAP`）；若 `method === "next_period"` 则明确提示下节点已锁定。
- **Gate**：`interest_rate` 为日利率，需 `/ 3` 折算为 8h 基准利率。
- **Hyperliquid**：基于实时 `ctx.funding` 反推 `P_bar_past`；死区（`≈0.00125%/h`）取 `I_8h = 0.01%` 并标注近似；已触及 `±0.5%/h` 封顶时按 `±4.05%` 给出保守边界并高亮警示。

## 本地验证

```bash
# 离线公式一致性校验（无需联网，需 macOS jsc 或 node）
python3 scripts/verify_formulas.py --offline

# 离线自动化测试套件（覆盖 7 所临界溢价反解、边界锁定、TWAP vs 等权、OKX 乘数合约与适配器 Mock）
python3 -m unittest discover -s tests -v

# 全量校验（含联网 Tier 1 历史回归与 7 所实时探测）
python3 scripts/verify_formulas.py
```

脚本与测试包含：
1. Python 与 `js/math.js` 核心公式一致性校验（误差 `< 1e-12`，需 macOS `jsc` 或 `node`）；
2. 7 所核心数学与离线适配器单元测试（正常区间、`W_rem=0` 边界锁定、反向极端拉回、线性 TWAP vs 等权 SMA、Bybit 倒序重排、Gate 日利率 `/3`、OKX direct-first / 乘数合约 / `next_period` / 缺口填充、Hyperliquid 死区与封顶）；
3. Tier 1（Binance / Bybit / Aster）`1h / 4h / 8h` 已结算历史周期回归误差评估（bp）；
4. 7 家交易所 `BTC` / `INIT` / `PEPE`（含 `1000PEPEUSDT` / `kPEPE` 乘数映射）及未上架容错实盘探测。

## 免责声明

本工具仅展示基于公开行情接口计算的估算结果，受交易所内部高频采样（如 5s）、动态溢价修正及接口延迟影响，可能与实际结算费率存在微小偏差，不构成任何投资建议。
