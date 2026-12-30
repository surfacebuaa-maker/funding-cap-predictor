# Funding Cap Predictor · 跨 7 大交易所资金费率满费率预测器

零构建纯静态前端工具，实时读取 7 家主流永续合约交易所的公开行情接口，按各交易所真实权重模型与原生溢价指数计算当前资金费率周期内的**预测结算费率**，并反解剩余周期内触发**正/负满费率（Cap / Floor）**所需的临界加权平均溢价。

- **在线地址**：https://surfacebuaa-maker.github.io/funding-cap-predictor/
- **技术栈**：原生 HTML + CSS + ES Modules + 内联 SVG（零构建、零外部依赖、移动端自适应、暗黑/白天双主题）

## 支持交易所、数据源与权重模型

| 交易所 | 精度分级 | 核心数据源（含非静默降级） | 权重模型 | 采样 / 已知误差来源 |
| :--- | :--- | :--- | :--- | :--- |
| **Binance** | Tier 1 原生溢价(1m) | `exchangeInfo` / `fundingInfo` / `premiumIndex` / `premiumIndexKlines` / `fundingRate` | **`1h` 等权 SMA；`>1h` 线性递增 (`w_i = i`)** | 官方 5s 采样；1h 当前以 1m 收盘值等权近似（60 点），逼近触顶时存在分钟内采样误差 |
| **Bybit** | Tier 1 原生溢价(1m) | `instruments-info` / `tickers` / `premium-index-price-kline`（倒序重排）/ `funding/history` | **全部周期（含 `1h`）线性递增 (`w_i = i`)** | 公开 API 不返单合约基准利率，默认 0.01%/8h（零利率例外需核对官方帮助中心） |
| **Aster** | Tier 1 原生溢价(1m) | `fundingInfo` / `exchangeInfo` / `premiumIndex` / `premiumIndexKlines` / `fundingRate` | **`1h` 等权 SMA；`>1h` 线性递增 (`w_i = i`)** | 官方 5s 采样；1h 当前以 1m 收盘值等权近似（60 点），临近封顶需注意误差 |
| **OKX** | Tier 2 原生溢价 | `funding-rate` / `premium-history`（分页、`start <= ts < end`）；失败显式降级 Mark-Index 代理 | 线性递增 (`w_i = i`) | 支持 `formulaType`、`method=next_period`（锁定节点与可预测节点隔离）；降级代理不计入确定性汇总 |
| **Gate** | Tier 2 原生溢价(1m) | `contracts`（日利率 `/3`）/ `premium_index`（`limit=1000`、秒级、`start < ts <= end`）；失败显式降级 Mark-Index 代理 | 线性递增 (`w_i = i`) | 自动读取特殊合约 `interest_rate`（如 `0`）；降级代理不计入确定性汇总 |
| **Bitget** | Tier 2 原生溢价(1m) | API v3 `candles?type=premium&limit=1000`（不足时 `history-candles` 分页）；失败显式降级 v2 Mark-Index 代理 | 线性递增 (`w_i = i`) | 1m 收盘与子分钟采样间存在 ~0.1–1bp 残差；公开 API 不返基准利率，默认 0.01%/8h |
| **Hyperliquid** | Tier 3 实时反推 | `POST /info` (`metaAndAssetCtxs`，按原始下标配对后过滤 `isDelisted`) | **5s 等权 SMA (`M=720`，上限 `±0.5%/h`)** | 死区 `+0.00125%/h` 输出 `[-0.04%, +0.06%]` 多解区间；封顶输出单侧保守界限；已过采样数为估算值 |

## 数学公式与边界规则

内部全程使用小数计算，仅在 UI 展示时转换为百分比。

- **权重模型**：
  - 等权 SMA：`W_tot = M`，`W_past = k`，`W_rem = M - k`，`S_past = Σ P_i`
  - 线性递增：`W_tot = M(M+1)/2`，`W_past = k(k+1)/2`，`W_rem = W_tot - W_past`，`S_past = Σ (i × P_i)`
- **正算公式**：
  - `P_bar = (S_past + W_rem × P_assumed) / W_tot`
  - `F(P_bar) = clamp((P_bar + clamp(I_8h - P_bar, -0.0005, +0.0005)) × (N / 8), F_min, F_max)`
- **临界平均溢价反解**（常规 `F_min < I_8h×N/8 < F_max`）：
  - `P_bar_upper* = F_max × (8 / N) + 0.0005`，`P_bar_lower* = F_min × (8 / N) - 0.0005`
  - `p_cap = (W_tot × P_bar_upper* - S_past) / W_rem`（`P_assumed >= p_cap` 正满）
  - `p_floor = (W_tot × P_bar_lower* - S_past) / W_rem`（`P_assumed <= p_floor` 负满）
  - **重要说明：临界溢价是剩余整个周期所需的加权平均溢价，不是瞬间价格触及该数值就会满费率。**
- **状态与收盘边界**：
  - 严格区分 **已收盘历史样本 (`observed`)**、**有限内部缺口前向填充 (`filled`)**、**已过缺失 (`missing`，禁止向前回填或当作未来)**、**未收盘报价 (`provisional`，仅用于实时 `P_now`)**、**未来采样 (`future`)**。
  - 删除无统计依据的「大概率锁定」提示；改为 `正常` / `逼近正满` / `逼近负满` / `按当前溢价预计正满` / `按当前溢价预计负满` / `剩余溢价归零仍正满` / `剩余溢价归零仍负满` / `采样完成，等待结算` / `已结算` / `数据不足` / `已过期`。
  - 倒计时归零后自动将上一周期标记为过期、失效缓存并重新拉取下一周期数据（即使未开启 30s 自动刷新）。
- **初始空态**：
  - URL 无 `?symbol=` 时不默认选中任何币种、不自动发起请求；仅在用户查询、点击筹码或 URL 携带有效 `?symbol=` 时拉取数据。

## 本地验证

```bash
# 语法检查
for f in js/*.js; do node --check "$f"; done
python3 -m py_compile scripts/verify_formulas.py tests/test_formulas.py

# 离线公式一致性校验（含独立参考分段公式 + JS/Python 一致性）
python3 scripts/verify_formulas.py --offline

# 离线自动化测试套件（覆盖 28 项计算/适配器/边界/UI 场景）
python3 -m unittest discover -s tests -v

# 全量校验（含联网 Tier 1 历史回归与 7 所实时探测）
python3 scripts/verify_formulas.py
```

## 免责声明

本工具仅展示基于公开行情接口计算的估算结果，受交易所内部高频采样（如 5s）、订单簿实时冲击价、基准利率配置差异及接口延迟影响，可能与实际结算费率存在偏差，不构成任何投资建议。
