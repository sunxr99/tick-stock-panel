# Wyckoff 结构信号引擎动态交易区间实施记录

基线：`feature/dev` / `821abb8d1ae0907435263a88f7a12a4a5e453e15`。动态区间现在由 `StrategyEngine._run_wyckoff_funnel()` 在实际策略运行时启用，并为个股详情提供中轴、阻力、支撑线。当前正式候选是 L3 与 L1 当日新检测/新确认的 V2 Spring/SOS/LPS 信号股的并集，再应用基础过滤；L2 `sos` 入选通道与 V2 的 SOS 事件是不同规则。VP5、VP20、VP60 和原 SOS/LPS 状态机阈值均未修改。漏斗内 CZSC B 点计算暂时停用。

改动文件：`backend/app/wyckoff/v2/{config,range_engine,engine,models,backtest}.py`、`backend/app/strategy/engine.py`、`backend/app/api/strategy.py`；`backend/tests/{test_wyckoff_range_adaptive,test_wyckoff_v2}.py`；`backend/scripts/{benchmark_wyckoff_adaptive,compare_wyckoff_adaptive_local}.py`；`frontend/src/{lib/api.ts,components/StockPanel.tsx,pages/Backtest.tsx,pages/Screener.tsx,pages/backtest/WyckoffV2Backtest.tsx}`；`docs/ai-context/index.md` 与本记录。

## 配置与算法

`WyckoffV2Config.range_detection_mode` 库默认仍为 `fixed`，沿用原 90 根回看、至少 40 根、原质量公式及固定模式事件输出。正式 Wyckoff 策略对全部 L1 股票显式使用 `adaptive`，扫描 `(20, 30, 45, 60, 90)` 个交易日窗口；当天新检测或新确认的 Spring/SOS/LPS 候选与确认事件可使股票入选，EVR 观察和往日未变化事件不入选。新参数均在 `WyckoffV2Config` 中独立配置并校验：最低质量 0.60、质量带 0.10、双边至少 2 次独立测试、触边间隔 3 根、区间内收盘比例至少 0.75、净漂移/平台宽度不超过 0.50、回归趋势位移/平台宽度不超过 0.50、宽度 2–16 ATR 且不超过支撑价的 45%；分位数边界质量扣 0.10。这些是研究初值，未经过广泛收益验证。

对事件索引 `i`，每个候选只读 `[i-W, i)`。ATR 与 Swing 极值按股票预计算一次；Swing 只使用在 `i-1` 前已得到右侧 `swing_window` 根 K 线确认的点。优先用候选窗口最近 5 个有效 Swing 的中位数形成支撑/阻力，少于 2 个时对该侧回退至 10%/90% 分位数，并降低质量。连续贴边仅算一次测试；必须离开边界区域、经过最小间隔再返回才计新测试。

质量按 `0.30×测试充分度 + 0.30×区间内比例 + 0.20×宽度适中度 + 0.20×趋势稳定度 − 分位数回退扣分` 计算，各分项裁剪至 0–1。拒绝理由与每个窗口的诊断一起保存在 `analysis.diagnostics["range_candidates"]`。合格候选中先找最高质量，再于距最高质量不超过 0.10 的候选中取最短窗口；若无合格候选，则不生成区间。每次事件只绑定一个主区间，`selected_range` 包含所选窗口及边界数据。

`_identify_range_id` 在 adaptive 模式下更新同一平台的最近观测，因此窗口起始日滚动不会立即生成新 ID；价格边界相差超过 1 ATR 或窗口缺乏足够重叠的区间不会合并。SOS、Spring、LPS 事件继续使用创建时冻结的区间快照，事件 ID 仍使用原来的 `symbol:event_type:date` 契约。固定模式的 API 事件快照继续省略新增的空诊断字段。

**与原设计的取舍：** 实测发现，长平台在截断回放时缺少首次合格观测，导致同一 SOS 的 `range_id` 与完整回放不同。动态模式因此无论 `full_replay` 参数如何，均从传入数据的第一根 K 线完整回放；只有固定模式保留原尾部回放快路径。此举保证相同输入下的事件、区间 ID 与冻结快照可复现，但使动态运行显著变慢。当前正式策略对全部 L1 股票运行 V2，耗时随 L1 数量和历史长度增长；需要为全市场实测运行时间留出余量。未来如需尾部快路径，须先引入持久化区间锚点或定义独立于历史起点的稳定身份。

新 L1 扫描的合成样本基准为 10 只、每只 320 根日 K 约 5.5 秒（单进程本地测试）；数千只股票的真实运行时间、API 超时和资源占用尚未实测。这个数字只能提示成本量级，不能作为生产环境耗时保证。

## 同一日线样本的对照

运行 `uv run --frozen python scripts/benchmark_wyckoff_adaptive.py --symbols 500`。下表样本为脚本生成的确定性 OHLCV，**不是市场实测收益**；两模式使用相同股票、日期和价格输入。

| 样本 / 截止日 | 模式 | 主窗口 | Creek | 质量 | SOS / LPS |
| --- | --- | ---: | ---: | ---: | --- |
| 前 60 日下跌、近 30 日横盘 / 2025-05-07 | fixed | 无 | 无 | 无 | 无 / 无 |
| 同上 | adaptive | 30 | 12.0445 | 0.7520 | 无 / 无 |
| 平台后放量突破和回踩 / 2025-06-24 | fixed | 无 | 无 | 无 | 无 / 无 |
| 同上 | adaptive | 90 | 12.0980 | 0.6667 | 2025-06-18 确认 / 2025-06-20 确认 |

本地仓库日线还对 `000819.SZ`、`000001.SZ`、`600519.SH` 做了同起点对照：

```text
uv run --frozen python scripts/compare_wyckoff_adaptive_local.py --start-date 2025-01-01 --as-of 2026-11-13
uv run --frozen python scripts/compare_wyckoff_adaptive_local.py --start-date 2025-01-01 --as-of 2026-11-25
```

| 股票 / 截止日 | fixed 主区间 / SOS | adaptive 主窗口 / Creek / 质量 | adaptive SOS / LPS |
| --- | --- | --- | --- |
| 000819.SZ / 2026-11-13 | 无 / 无 | 90 / 12.4700 / 0.7961 | SOS 检测 / 无 |
| 000001.SZ / 2026-11-13 | 无 / 无 | 45 / 11.7850 / 0.6541 | SOS 检测 / 无 |
| 600519.SH / 2026-11-13 | 无 / 无 | 无 | 无 / 无 |
| 000819.SZ / 2026-11-25 | 无 / 无 | 截止日无合格区间 | 11-13 SOS 确认 / 11-17 LPS 候选 |
| 000001.SZ / 2026-11-25 | 无 / 无 | 截止日无合格区间 | 11-13 SOS 确认 / 11-19 LPS 候选 |
| 600519.SH / 2026-11-25 | 无 / 无 | 无 | 无 / 无 |

两次本地市场数据查询分别读取 451 / 459 根日 K；同一次查询中两模式使用相同的仓库日线 OHLCV。这里只验证了具体样本的识别与状态转移；广泛样本的误报、假突破和后续收益仍待评估。增加信号数量不代表策略收益改善。

对同三只股票从 2025-01-01 至 2026-11-25 的 459 根日 K 另跑完整历史回测（命令追加 `--include-outcomes`）。fixed 产生 3 个事件（1 个 SOS 确认、1 个 Spring 确认、1 个 Spring 硬失效）；adaptive 产生 33 个事件（9 个 SOS 确认、1 个经典 LPS 确认、5 个经典 LPS 失败、2 个经典 LPS 候选；Spring 有 2 个确认、5 个硬失效、3 个测试拒绝）。这些是**截至末日的最终状态数**，不代表当日已知的状态或独立交易次数。

下表只取标准入场策略，信号后下一交易日开盘买入、T+N 收盘计收益。每格为 `可计算样本数 / 平均收益率`；没有未来 N 根 K 的信号不纳入该格。样本极少，未计交易成本、滑点、基准或行业差异。

| 模式 / 标准入场 | T+5 | T+10 | T+20 |
| --- | ---: | ---: | ---: |
| fixed / Spring | 1 / +4.15% | 1 / +2.91% | 1 / +1.92% |
| adaptive / Spring | 2 / +2.43% | 2 / +1.04% | 2 / +2.70% |
| adaptive / LPS | 1 / -5.03% | 1 / -6.47% | 1 / +6.19% |

这一小样本只用于检查研究回测管线。它提示动态模式显著增加事件数，却没有提供足够的独立样本证明收益改善；后续需固定复权口径、基准指数、行业快照与更大样本池，分开统计假突破、确认率和 5/10/20 日收益。

## 实测性能

同一脚本重复运行，单进程、同一 91 根日线样本，按模式依次处理不同股票代码；RSS 为每 100 只采样一次的进程内存，不能视为严格瞬时峰值。尾部请求中 fixed 使用尾部快路径，adaptive 为保证区间身份一致性使用完整回放。

| 数量与回放 | fixed | adaptive | adaptive / fixed |
| --- | ---: | ---: | ---: |
| 500 只，默认调用 | 4.581 秒（9.162 ms/只） | 35.341 秒（70.683 ms/只） | 7.71× |
| 5000 只，默认调用 | 45.112 秒（9.022 ms/只） | 355.993 秒（71.199 ms/只） | 7.89× |
| 500 只，完整回放 | 8.122 秒（16.244 ms/只） | 31.051 秒（62.103 ms/只） | 3.82× |

5000 只默认调用的采样峰值 RSS 增量为 fixed 0.29 MB、adaptive 0.14 MB。ATR/Swing 预处理每只股票只执行一次，但每个事件日仍需要评估多个候选窗口。默认调用中动态模式的完整回放和多窗口计算共同构成主要时间开销；内存结果只能说明本合成样本没有明显逐只累计增长，不能替代真实数据规模下的峰值剖析。

## 验证和边界

- 动态接入前，`uv run --frozen python -m pytest tests/test_wyckoff_range_adaptive.py tests/test_wyckoff_v2.py tests/test_wyckoff_v2_backtest.py tests/test_wyckoff_funnel.py tests/test_strategy_wyckoff_cache.py -q` 曾通过 38 项、0 项失败；覆盖短历史、零 ATR、趋势、独立测试、Spring 影线、质量带、未来前缀、区间滚动、事件冻结、研究参数网格及固定模式回归。参数网格的零事件样本还暴露了回测汇总重复事件率除以零的问题，已为该路径加入零分母保护。此次将 adaptive 接入正式 Wyckoff 运行和详情接口后未重跑测试。
- `uv run --frozen python -m ruff check`（改动的 Python 文件）、`pnpm build`、`git diff --check`：均通过。
- 后续启用动态区间的接线改动：`pnpm build` 与 `git diff --check` 通过。对两个整文件运行 Ruff 时有 47 条诊断，均位于本次接线改动范围之外；所改行没有 Ruff 诊断。该接线改动未重跑回归测试。
- 相同输入的动态模式 `full_replay=True/False` 输出完全一致，包括事件、`range_id` 与区间快照；前缀追加未来 K 线不改变先前已确认区间。若输入数据本身被截断到不同历史起点，首次合格区间可能仍发生身份差异；跨数据截取版本持久化 `range_id` 前须引入稳定锚点。
