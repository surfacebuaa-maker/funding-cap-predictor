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
| **OKX** | Tier 2 原生溢价 | `public/time`（RTT 中点校时）/ `funding-rate` / `premium-history`（分页、`start <= ts < end`）；失败显式降级 6 列 Mark/Index 代理（校验 `row[5]` confirm） | 线性递增 (`w_i = i`) | 支持 `method=next_period` 隔离；`formulaType=noRate` 未验证规则自动暂停预测；`fr.ts` 仅作行情滞后提示；降级代理不计入确定性汇总 |
| **Gate** | Tier 2 原生溢价(1m) | `contracts`（日利率 `/3`）/ `premium_index`（`limit=1000`、秒级、`start < ts <= end`）；失败显式降级 Mark-Index 代理（`from`/`to` 禁传 `limit`，按开盘时间 `start <= ts < end` 且收盘后入账） | 线性递增 (`w_i = i`) | 自动读取特殊合约 `interest_rate`（如 `0`）；降级代理不计入确定性汇总 |
| **Bitget** | Tier 2 原生溢价(1m) | API v3 `candles?type=premium&limit=1000`（不足时 `history-candles` 分页）；失败显式降级 v2 Mark-Index 代理 | 线性递增 (`w_i = i`) | 1m 收盘与子分钟采样间存在 ~0.1–1bp 残差；公开 API 不返基准利率，默认 0.01%/8h |
| **Hyperliquid** | Tier 3 实时反推 | `POST /info` (`metaAndAssetCtxs`，按原始下标配对后过滤 `isDelisted`) | **5s 等权 SMA (`M=720`，上限 `±0.5%/h`)** | 封顶容差 `1e-12`（对齐 10 位小数精度）；死区精确返回 `+0.00125%/h` 并以至少 5 位小数展示；已过采样数为估算值 |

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
  - 删除无统计依据的「大概率锁定」提示；区分实时模式（`按当前溢价预计正满` / `按当前溢价预计负满`）与推演模式（`按假设溢价预计正满` / `按假设溢价预计负满`，顶部汇总切为「推演满费率」）。
  - 主表临界溢价默认展示 **4 位小数**（临近结算 6 位、`≥100%/1000%` 自适应缩减），显式标注 `≥` / `≤`，正满向上取整 `ceil`、负满向下取整 `floor`，确保回代情景推演一定触发满费率。
  - **独立跨周期追踪（`rolloverTracker`）**：到结算时刻后将「上期已结算」与「成功切换下一周期」解耦；即使收到上期实结、首次 HTTP 503/超时或未开 30s 自动刷新，也按 `0s/5s/10s/20s/30s/60s` 退避重试并主动失效缓存；上期实结仅作历史展示，立即移出本期预测汇总；多次失败后提示「下一周期数据暂不可用」并低频（60s）继续恢复。
  - **统一周期一致性校验与可信快照**：为每个 `(exchangeId, symbol, contract)` 独立维护最后一次可信周期快照（与临时展示表分离，`runSearch` 清表/刷新/报错/空数据/异常不清除）；冷启动、手动刷新、重交同币种、30s 自动刷新、休眠跨多期恢复、参数提前到达与倒计时换期共用同一校验入口 `validatePeriodConsistency`。拦截参数来源退化、结算时刻未变但周期提前变化、旧周期回归、跨期网格不对齐及历史结算接口失败（HTTP 503 等）；冲突时标「周期参数同步中」、暂停预测、失效对应单所缓存并退避重试；跨多周期且历史结算接口不可用但网格对齐并观测到参数变更（或重试耗尽）时降级为「历史核验降级」，排除出确定性汇总并低频复核。
  - **多候选溢价源与 OKX 跨期旧报价隔离**：所有可用溢价源统一封装为候选对象（含 `timestamp`、`timestampKind`、`isCurrentPeriod`、`freshness`、`isReliable`），区分 OKX `funding-rate.ts`（**接口返回时间**）与 `premium-history.ts`（**采样生成时间**）；严禁早于本期起点的旧报价进入实时预测及确定性汇总；按当期有效性、新鲜度与真实时间戳择优（不再固定优先 `fr.premium`），严重过期（`>= 180s`）且无可靠候选时暂停实时预测（保留历史可靠时的情景推演）；`k=0` 若仅有上期或无有效行情则「等待新周期行情」并重试。
  - **部分恢复保留剩余重试与异常收盘时间校验**：分离周期时间确认、参数确认、暂定溢价存在、历史可计算性与可恢复缺口；`expectedPastCount > 0` 且历史不足时，即便收到暂定 K 线或部分样本也保留剩余有限退避重试（不重置 `attempts`）。`computeWeightedPremiumState` 统一校验 K 线 `openTime` 与 `closeTime`（兼容 `openTime + 59999/+60000`，拦截 `0`/`null`/`""`/`NaN`/负数/`< openTime`/明显晚于边界/秒毫秒混用），异常收盘时间回退规范槽位收盘边界；`confirmed === false` 绝不计入已完成权重，未来未开始 K 线/样本绝不进入 `provisionalPremium`。
  - **空行情等待与溢价滞后分离**：换期后时间与参数均已确认但尚无可用当期溢价数据时标记「等待新周期行情」，保留有限次（最多 6 次）退避重试（`k=0` 且含有效当期暂定溢价时仍可正常预测；`unlisted`/`delisted`/`noRate` 立即退出重试）。独立追踪报价更新延迟与溢价采样延迟及 `pNowSource`，缺少应收盘分钟并回用历史收盘时在主表显式标记「溢价滞后 / 沿用上次收盘溢价」且排除出确定性汇总。
  - **推演精度、精确触限与单侧保守界**：情景输入框支持任意小数精度（`step="any"`，不受 `±10%` 滑块截断），顶部/表格/详情/差值/SVG 同步保持区分精度；触限判定统一使用仅含 IEEE-754 机器浮点容差的 `getFundingLimitStatus`（移除固定 `1e-9` 业务容差），未精确触限时自动提精度并显示「逼近」；Hyperliquid 单侧预测界限使用 `roundBoundPct` 向外保守取整（`>=` 向下、`<=` 向上），确保显示不等式恒成立。
- **1 分钟采样精度限制说明**：
  - 实测 Binance 与 Aster 公开 `premiumIndexKlines?interval=5s` 均返回 `HTTP 400 (-1120 Invalid interval.)`，纯静态前端无法直接获取历史 5s 溢价序列，因此 1h 仍采用 1m 等权近似并在界面明确提示：`当前采用1m近似采样，实际结算可能因5s采样差异触及上下限。`（禁止放宽封顶容差或硬编码修正系数）。
  - 后续若需逼近官方 5s 采样，可在不引入后端/数据库/付费 API 的前提下评估浏览器打开期间订阅公开 WebSocket 实时流（仅能补充开页后的高频样本，无法回填开页前历史）。
- **初始空态**：
  - URL 无 `?symbol=` 时不默认选中任何币种、不自动发起请求；仅在用户查询、点击筹码或 URL 携带有效 `?symbol=` 时拉取数据。

## 本地验证

```bash
# 语法检查
for f in js/*.js; do node --check "$f"; done
python3 -m py_compile scripts/verify_formulas.py tests/test_formulas.py

# 离线公式一致性校验（含独立参考分段公式 + JS/Python 一致性）
python3 scripts/verify_formulas.py --offline

# 离线自动化测试套件（覆盖 34 项计算/适配器/边界/UI/R5 回归场景）
python3 -m unittest discover -s tests -v

# 全量校验（含联网 Tier 1 历史回归与 7 所实时探测）
python3 scripts/verify_formulas.py
```

## 免责声明

本工具仅展示基于公开行情接口计算的估算结果，受交易所内部高频采样（如 5s）、订单簿实时冲击价、基准利率配置差异及接口延迟影响，可能与实际结算费率存在偏差，不构成任何投资建议。
