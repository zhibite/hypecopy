# Scout：跟单候选的历史回放

Scout 用候选钱包的真实成交，按 hypecopy 自己的仓位、风控、手续费规则回放一遍，
回答的问题是：

> 如果我当时用现在的配置复制这个地址，我的纸盘账户会变成什么样？

它不是看对方自己的 PnL，也不是用另一套回测代码。核心的 `update_ledger` 和
`plan_trade` 直接从 `strategy.py` 导入，和实盘纸盘引擎共用。

## 使用方式

### Dashboard

1. 打开 `/scout`。
2. 选择候选来源：`watchlist core`、`watchlist 全部 tiers`，或只跑自定义地址。
3. 选择窗口（7/30/90 天）、模拟权益。
4. 点击“开始回放”。任务在 Web 进程的后台线程里运行，页面会显示进度并自动刷新。
5. 点击结果行的地址进入详情页，查看模拟权益曲线、成交和跳过原因。

结果存放在 `runtime/scout.db`，和纸盘状态库 `runtime/hypecopy.db` 分开。

### CLI

```bash
python -m cli scout --config config.paper.json --days 30 --equity 10000
python -m cli scout --config config.paper.json --tiers core --addresses 0xabc...
```

CLI 会打印按评分排序的表格。

## 数据流

```
watchlist / 自定义地址
        │
        ▼
HL /info：clearinghouseState（权益、逐币杠杆）
          userFillsByTime（窗口内真实成交）
          metaAndAssetCtxs（szDecimals、币种最大杠杆）
          candleSnapshot（仅持仓区间，1m/5m/15m/1h）
        │
        ▼
runtime/scout.db：fills 缓存、candles 缓存、results、运行状态
        │
        ▼
replay.simulate() ──> replay.score() ──> 结果行
```

## 回放规则

### 1. 成交 → 仓位事件

- 用 HL fill 的 `startPosition + signed sz` 计算成交后的仓位，不依赖 `dir` 字符串。
- 只保留主 DEX 永续：跳过现货（`@`/`/`）、outcome（`#`）和 HIP-3（`:`）。
- 翻转拆成“平旧方向 + 开新方向”两个事件，因为复制账户无法原子反手。
- 按引擎的轮询间隔（`poll_interval_sec`，默认 20 秒）合并同一币种的成交：
  一个轮询内开平往返在实盘引擎里是看不到的，回放也不计入。

### 2. 账本

- 窗口开始时目标已持有的仓位视为 baseline，不复制存量，只复制之后的加仓、减仓、平仓和反手。
- 使用 `strategy.update_ledger`，和实时纸盘完全同一套逻辑。
- 每个目标地址单独一条账本，不做多地址净额合并。

### 3. 仓位与执行

- 缩放：`allocation_per_address × 自己权益 / 目标权益`，与实时引擎一致。
- 目标权益使用**当前**账户权益，并在整个窗口当作常数（见“已知偏差”）。
- 杠杆：复制目标当前逐币杠杆，受币种最大杠杆和 `scout_max_leverage` 封顶。
- 每笔模拟成交使用下一根 K 线的开盘价 ± `slippage_bps`；没有 K 线时退回成交价。
- 手续费 `taker_fee_bps`；开仓不扣现金，只占用保证金；平仓结算已实现盈亏。
- 逐仓强平：维持保证金近似 `1 / (2 × 币种最大杠杆)`，
  `liq = entry × (1 ∓ distance)`；K 线最低/最高价触及强平价即按保证金损失平仓。
- 风控沿用 `plan_trade`：单币上限、总敞口上限、最多持仓数、冷却、最小交易额。
- 保证金不足时会跳过并重试，计入“保证金不足”。

### 4. 评分

```
raw = 模拟收益% / max(5, |最大回撤%|) - 10 × 强平次数
score = clamp(raw, -100, 100)
```

复制开仓少于 5 笔时，评分被压到 `-200` 附近，排在所有有真实样本的地址之后，
避免两三笔运气交易冲到榜首。出现模拟强平的地址会带上 `liquidated` 标记。

## 指标说明

| 指标 | 含义 |
|---|---|
| `return_pct` | 期末权益 / 初始模拟权益 - 1 |
| `max_drawdown_pct` | 窗口内峰值到谷值的回撤 |
| `liquidations` | 模拟强平次数 |
| `copies` | 复制开仓次数（不含加仓） |
| `fills` | 模拟成交总笔数 |
| `capacity_pct` | 复制开仓 / (复制开仓 + 因限额/最小额/保证金跳过) |
| `fees` | 模拟手续费 |
| `fills_in_window` | 目标在窗口内的主 DEX 永续成交数 |
| `skipped` | 执行层跳过原因计数 |
| `signal_skips` | 目标信号因阈值/存量仓被忽略的计数 |

## 已知偏差

1. **目标权益是常数。** 如果目标在窗口内大额出入金或权益翻倍，缩放会失真。
   窗口内已经平掉、当前不再持有的币种没有实时杠杆可读，回放使用币种最大杠杆
   再受 `scout_max_leverage` 封顶，可能和当时的真实杠杆不同。
2. **幸存者偏差。** 候选来自当前 watchlist/榜单，已经爆仓退场的钱包看不到。
3. **单一窗口过拟合。** 只看 30 天容易选出近期运气好的地址，建议同时看 7d/90d。
4. **轮询粒度。** 20 秒轮询会漏掉同一周期内的开平往返；这是对实盘能力的忠实近似，不是缺陷。
5. **强平是近似。** 维持保证金、逐仓/跨仓、资金费都没有精确建模；未计资金费。
6. **滑点是假设。** 固定 bps，不考虑盘口深度；大额复制需要额外折扣。
7. **HIP-3 不复制。** 和实时引擎一致，tokenized stocks 等非主 DEX 仓位不进入回放。
8. **超高频地址可能截断。** `userFillsByTime` 分页上限由 `scout_max_fills_pages`
   控制；达到上限的地址只回放了较近的一部分成交，评分可能失真。

## 配置项

```json
{
  "scout_window_days": 30,
  "scout_sim_equity_usd": 10000.0,
  "scout_candle_interval": "1m",
  "scout_max_leverage": 10,
  "scout_max_candidates": 30,
  "scout_max_fills_pages": 60,
  "scout_candle_chunk": 5000
}
```

- `scout_candle_interval`：`1m` 最精确，但请求最多；`5m`/`15m`/`1h` 更快。
- `scout_max_candidates`：单次运行最多回放的地址数。
- `scout_max_fills_pages`：`userFillsByTime` 分页上限，防止异常数据导致无限请求。
- `scout_candle_chunk`：单次 `candleSnapshot` 最多 5000 根。

## 相关文件

| 文件 | 作用 |
|---|---|
| `replay.py` | 成交重建、账本回放、模拟账户、强平、评分 |
| `scout.py` | HL 读取、缓存、批量运行、后台线程 |
| `web/app.py` | `/scout`、`/scout/{address}`、`/api/scout/status` |
| `web/templates/scout.html` | 候选列表与运行表单 |
| `web/templates/scout_detail.html` | 单地址详情与权益曲线 |
| `web/static/app.js` | 曲线绘制、悬浮提示、运行状态轮询 |
| `tests/test_replay.py` | 合并、反手、盈亏、强平、评分测试 |
| `tests/test_scout.py` | 候选解析、数据库、状态测试 |
| `tests/test_web.py` | Scout 页面与 API 测试 |
