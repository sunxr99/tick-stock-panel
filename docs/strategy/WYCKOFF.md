# Wyckoff 当前规则与参考源码研究

## 当前进度（2026-11-28）

正式候选为 **`(L3 ∪ L1 当日有效 V2 信号股) ∩ 基础过滤结果`**。V2 在 L1 上独立扫描，不要求先通过 L2/L3；使用动态交易区间。Spring 回测观察候选、EVR、失效事件及往日未变化的事件不独立触发入选。旧 L4 观察器不控制正式准入；漏斗内 CZSC B 点计算暂停，独立 CZSC 策略和个股分析保留。

Wyckoff 观察池启用后，V2 检测范围扩大为 L1 与在池股票的并集；在池但不属于 L1 的股票只更新观察池，不进入正式候选。入池、期限与手动移出规则见 [Wyckoff 观察池](WYCKOFF_WATCHLIST.md)。

2026-11-28 已完成 Spring 回测候选/需求确认、低供应直接转强确认、经典及浅 LPS 边界修复、事件日期标记和缓存版本更新。L1 扫描已有完整分析归档、逐日动态区间扫描归档及默认双进程；策略卡加载时显示计时，完成后在黄色结果数后显示本次耗时。

**尚未实现：支撑区域＋盈亏比入场评估。** 当前 `LPS_CONFIRMED` 和 Entry 表示规则上的供应测试/局部转强，没有检查买入区域、目标空间或实际成交盈亏比。图上仍存在入场样式标记，不代表已经完成上述评估。下一步设计与验证清单见[实施进度](../implementation/wyckoff-adaptive-range.md)。

本文以下分别描述 Legacy 观察器、当前 V2 和历史研究报告。旧报告不能用来证明 2026-11-28 新规则的收益。最新定向验证为后端 69 项、前端标记 6 项及前端构建通过；尚未在本次修改后重启联调、全市场重跑或重新做长期收益验证。

## 上游参考源码结论

本节的“上游”指 `reference/WyckoffTradingAgent/WyckoffTradingAgent-main`，不是当前 TSP V2。上游不是一套完整、确定性的 Wyckoff A-E/吸筹/派发引擎。可复用的确定性核心集中在 `core/wyckoff_structure.py`：交易区间、Spring、SOS、LPS、EVR；大量叙事、Phase、推荐和解释来自 `agents/`、`cli/`、`workflows/`、`core/prompts.py` 的 LLM/工作流层，默认不迁移。

| 能力 | 判定 |
|---|---|
| Trading Range、Spring、SOS、LPS、EVR | 上游确定性算法；上游 structure shadow 为 observation-only |
| Accum_A/B/C、Markup | 简化诊断标签；不是完整 Phase A-E 状态机 |
| Accumulation、Distribution、PS/SC/AR/ST、BC、UT/UTAD、SOW、LPSY | 未见完整确定性实现；不得声称已有算法 |
| Volume、价格变化、ATR、区间测试 | 特征和触发条件 |
| 自然语言阶段解释/投资建议 | LLM/Agent 判断 |

## Legacy L4 研究观察器规则

本节仅描述 `backend/app/wyckoff/wyckoff_structure.py` 与
`backend/app/wyckoff/config.py` 中的旧观察器，不代表下节 V2 或正式准入规则。
计算输入为日线 OHLCV；单只股票少于 60 根 K 线时，不计算结构触发。

### 1. Trading Range（交易区间）

区间候选使用最近 90 根 K 线，且排除最新一根 K（`exclude_last=1`）；实际候选至少要有
40 根。这样最新日的价格和成交量不会参与“事前”区间的构造，随后才用最新 K 线检测信号。

- 支撑位：优先取最近 5 个摆动低点的中位数（至少有 2 个摆动低点）；不足时取候选区间的
  10% 分位低价。
- 阻力位：同理，优先取最近 5 个摆动高点的中位数；不足时取 90% 分位高价。
- 摆动点：使用 3 根 K 的左右窗口确认局部高/低点。
- 宽度：`(resistance - support) / support` 必须在 4% 到 45% 之间。45% 是当前配置
  `spring_tr_max_range=30%` 经过实现中的容许放大后得到的实际限值。
- 漂移：候选第一根与最后一根 close 的变化不得超过 18%。
- 测试次数：low 落在 `support × 1.035` 以下、high 落在 `resistance × 0.965` 以上的次数，
  两侧都至少为 2。

`quality_score` 仅描述这个区间的几何质量：

`0.45 × 测试分 + 0.35 × 宽度分 + 0.20 × 低漂移分`

其中测试分最多按 6 次测试归一化；理想宽度为 `clamp(ATR% × 4, 6%, 40%)`。该分数目前
没有最低门槛，也不参与最终候选排序。

### 2. 最新 K 线触发的四类信号

以下规则都在已找到交易区间后，对最新一根日 K 执行（LPS 默认查看最近 2 根 K）。它们是
**形态触发**，不是自动下单或已确认买点。

| 信号 | 当前精确条件 | 当前触发分数 |
|---|---|---|
| SOS | `close ≥ resistance × 0.99`；当日涨幅 `pct_chg ≥ 6%`；最新成交量 / 前 20 根平均成交量 `≥ 3.0` | `量比 + max((close - resistance) / resistance × 100, 0) + quality_score` |
| Spring | `min(前一日 low, 当日 low) ≤ support × 0.995`；`close > support × 1.005`；`close < mid + width × 0.25`（即处于区间下方约 75%）；最新成交量 / 前 5 根平均成交量 `≥ 1.3` | `(close - support) / support × 100 + quality_score` |
| LPS | 最近 2 根最低价 `≤ support + width × 0.15`；最新 close 高于 support 至少 `0.25 ATR`、不低于前日 close，且 `CLV ≥ 0.55`；最近 2 根内最高成交量 / 其前 60 根最高成交量 `≤ 0.65` | `1 - 量比 + quality_score + CLV` |
| EVR | 开关启用；最新成交量 / 前 20 根平均成交量 `≥ 1.8`；`close ≤ mid`；当日涨跌幅在 `[-2%, 2%]`；`close ≥ support × 0.98` | `量比 + quality_score` |

这里的“前 N 根”均不含最新触发日。SOS 没有额外要求“昨日收盘在阻力下方”，因此它识别的是
当前仍位于或已经站在阻力附近的放量强势日，而不保证是首次刚突破的那一天。LPS 也不是完整的
“SOS 后回踩确认”状态机：现实现只检查价格靠近区间下部、守住支撑及近期缩量。

旧观察器没有 Spring Test、Shakeout、UTAD、SOW、LPSY 或完整 A–E 阶段序列的确定性规则；V2 已有 Spring Test。所有
信号应在日 K 收盘后才视为有效；盘中显示只是未闭合 K 的暂态结果。

### 3. 阶段标签不等于过滤或信号

当前 `stage_map` 的标签是简化位置诊断：close 在阻力之上为 `Markup`；否则命中 Spring/LPS
为 `Accum_C`；再否则价格位于支撑至区间宽度 35% 内为 `Accum_B`；其余为 `Accum_A`。
它不是完整 Wyckoff Phase A–E，也不会单独过滤候选。

### 4. 评分与正式结果的边界

有局部数值，但**没有统一的 Wyckoff 评分、排序或交易评分体系**：

- `TradingRange.quality_score` 是区间质量分；只作为信号分数的一个加项，不设阈值、不用于排序。
- SOS、Spring、LPS、EVR 各自会产生 `trigger score`，但量纲不同：SOS/EVR 主要是量比，
  Spring 是价格回收幅度，LPS 是缩量程度。因此这些分数不能跨信号直接比较，也没有归一化为
  0–100 分。
- 正式结果已为 L3 与 L1 当日有效 V2 信号的并集，再应用基础过滤；旧 L4 形态标签保存在 `wyckoff_legacy_signals`，不决定入选。
- 通用策略字段 `score=None`、`scores={}`。列表使用独立的研究强度字段排序，并提供 `research_candidate_score/status` 与 Sector/RS 上下文；这不是经过收益校准的 V2 买点评分。仅有当前 TDX 成分观察时，相关研究分数标为不可用。

因此，当前列表的默认顺序不应被理解为 Wyckoff 强弱排名。若未来需要评分，应另行设计并验证：
区间质量、信号类型/新鲜度、突破或回收确认、量能、相对强度、止损距离及回测结果等应有统一口径；
这不属于当前四类信号的既有计算。

## V2 独立事件引擎

自 2026-09-06 起，项目新增 `backend/app/wyckoff/v2/` 作为与旧观察器并行的独立引擎。它不读取
`wyckoff_structure` 的 signal、stage 或 score 输出；旧模块仍保留为对照和历史兼容层。正式运行的 V2 当前为
`mode=l1_signal_scan`、`affects_formal_selection=true`：L1 中当日符合条件的信号股可以绕过 L2/L3 加入最终候选。

V2 对每个事件日仅使用该日之前的 K 线建立交易区间，冻结当时的 support、Creek（resistance）、
ATR 容差和边界；后续回放不会移动这些参照物。正式策略显式使用 `adaptive`，从传入历史的首根 K 线完整回放以保持区间身份；库配置默认仍为 `fixed`，仅固定模式保留尾部快路径。两者均不会把未来 K 线用于早期事件判定。

- Range：正式动态模式扫描 20/30/45/60/90 个交易日，质量至少 0.60，宽度 2–16 ATR、支撑价的 45% 安全上限，以及两侧至少两次独立测试。固定模式保留 4–12 ATR 的原规则。细节见[动态区间实施记录](../implementation/wyckoff-adaptive-range.md)。
- Spring：以 ATR 穿透、收盘位置 CLV 判断，按量分为 LOW_SUPPLY、NEUTRAL、HIGH_EFFORT。仅低供应检测当日产生 `spring_aggressive` 预警。后续区分回测观察候选、有效供应测试、回测后需求确认和低供应直接转强，详见下表。
- SOS：要求前日仍在 Creek 附近或之下、close 超过 Creek 至少 0.3 ATR、当日振幅至少 1.2 ATR、
  CLV 至少 0.70、成交量在自身历史窗口处于至少 80% 分位。下一个闭合 K 未跌回 Creek 才成为
  `SOS_CONFIRMED`；失败状态终止该 SOS 的后续跟踪，不能再次复活。
- LPS：只允许由 `SOS_CONFIRMED` 作为 parent；围绕该 SOS 冻结的 Creek 回踩，检查回撤深度、
  相对 SOS 的缩量和局部转强。跌回 Creek 下方的失效线会标记 `LPS_FAILED`，不会继续保留为信号。
- EVR：拆成 `EVR_BULLISH_ABSORPTION` 与 `EVR_BEARISH_DISTRIBUTION` 两类观察证据，不作为默认
  多头或入场信号。

### V2 信号 状态和入场的逐项解析

V2 的 `Event`（结构事实）、`State`（该事实的后续状态）与 `Entry`（规则产生的研究入场记录）是
三个独立字段。下表中的数值来自 `wyckoff/v2/config.py` 的研究默认值；它们不是传统 Wyckoff 的
固定教条。当前正式候选已消费这些事件；Entry 尚未经过支撑区域、目标价和盈亏比的联合评估。
本节“回测”指 Spring 后的供应回踩测试（Test），与历史收益回测区分。

| 类别 | 事件或状态 | 当前判定 | 对结果的含义 |
|---|---|---|---|
| Spring | `SPRING_HIGH_EFFORT` | low 低于 support，但穿透不超过 `1.5 ATR`；close 回到 support 上方；`CLV ≥ 0.60`；成交量 / 前 20 根中位量 `≥ 1.30` | 高量 Spring 检测候选；不生成当日激进入场，需观察后续测试和需求。 |
| Spring | `SPRING_LOW_SUPPLY` | 与上述价格及 CLV 条件相同，且量比 `≤ 0.80` | 低供应 Spring 候选；检测日生成 `spring_aggressive` 观察记录。 |
| Spring | `SPRING_NEUTRAL` | 与上述价格及 CLV 条件相同，且量比在 `(0.80, 1.30)` | 中等量能 Spring；单独保留统计，不能错误称为低供应。 |
| Spring | `WAIT_TEST` | Spring 后尚未出现有效 Test，最长观察 10 根闭合 K | 不生成入场。low 跌破 Spring low 减冻结容差，转 `HARD_INVALIDATION`；无合格 Test 到期按有无回测行为记 `TEST_REJECTED/TEST_TIMEOUT`。 |
| Spring | `SPRING_TEST_CANDIDATE` | 历史版本的低 CLV 观察状态，保留旧记录的读取与展示 | 新回放不再按 CLV 将合格供应测试分流到该状态。 |
| Spring | `TEST_VALID` | low 严格高于 Spring low，且距冻结 support 不超过 `1` 个冻结 ATR；close ≥ support − `0.5` 个冻结 ATR；RVOL20 ≤ `0.8`，或量 / Spring 量 ≤ `0.6` 且 RVOL20 ≤ `1.2`；振幅不超过 Spring 的 80%，TR / 前日 ATR ≤ `1`；未触发 Test 负面过滤 | 记录 `tested_at`，产生 `spring_standard`；CLV 仅诊断，合格供应测试统一进入该状态。 |
| Spring | `SPRING_CONFIRMED`：有效 Test 后 | `TEST_VALID` 后 close 突破 Test high | 记录需求确认日，产生 `spring_conservative`；保留原基线，不强制叠加所有需求变体条件。 |
| Spring | `SPRING_CONFIRMED`：历史回测候选后转强 | 旧候选的强需求确认分支保留；新回放的合格 Test 统一走上面的有效 Test 确认规则 | 旧 `spring_test_confirmed` 仍可读取；有效 Test 10 根内无后续确认则 `NO_FOLLOW_THROUGH`。 |
| Spring | `SPRING_CONFIRMED`：低供应直接转强 | 仅 LOW_SUPPLY，无回测记录；原 10 根等待期内 low 守住 Spring low，close 超过 Spring high + `0.2` 个当日 ATR，阳线、`CLV ≥ 0.65`、量不低于前 20 根中位量 | 产生 `spring_direct_confirmed`，路径 `direct`；NEUTRAL/HIGH_EFFORT 不走此路径。 |
| SOS | `SOS_DETECTED` | 前日 close 不高于 Creek 加容差；当日 `close - Creek ≥ 0.3 ATR`、振幅 `≥ 1.2 ATR`、`CLV ≥ 0.70`、成交量处于自身前 120 根至少 80% 分位 | 真正突破 Creek 的候选事件；本身不直接生成 Entry。 |
| SOS | `SOS_CONFIRMED` | 后续闭合 K 的 `close ≥ Creek`；先检查价格确认/破位，再检查仍处于容差带内的等待超时（默认 5 根） | 冻结该 SOS 的 Creek；它是后续 LPS 的唯一合法 parent，不产生 Entry，图表用中性结构标记。确认前 close 低于 Creek 减容差或等待超时，转 `SOS_FAILED`。 |
| 经典 LPS | `LPS_CANDIDATE` | 已有 `SOS_CONFIRMED`，从确认后的下一根开始、距 SOS 检测不超过 20 根；low 到 Creek + `1` 个当日 ATR 内；创建当日 close 不低于 Creek − `0.5 ATR`，下探深度不超过 `2 ATR` | 开始跟踪回踩；候选当日先检查失效，破位不创建。失效收盘价冻结为 Creek − `0.5` 个候选日 ATR。 |
| 经典 LPS | `SUPPLY_TEST` | 候选起至当日成交量中位数 / SOS 量 `≤ 0.65`，且 / 当日前 20 根中位量 `≤ 0.90`，未破失效线且累计低点深度不超过 `2` 个当日 ATR | 供应测试一旦通过即保留该阶段；后续确认日不重新强制缩量。 |
| 经典 LPS | `LPS_CONFIRMED` | 已通过 `SUPPLY_TEST`，close 突破此前最多 3 根回踩 K 的最高价 | 产生 `lps_classic_standard`，保留 `lps_standard` 兼容别名。突破局部高点不等于盈亏比合格。 |
| 浅 LPS | `LPS_SHALLOW_CANDIDATE` → `LPS_SHALLOW_CONFIRMED` | 已确认 SOS 后的下一根起、距检测 20 根内；low 不回到 Creek 下方，Creek 至峰值推进至少 `1` 个当日 ATR，创建时回撤 20%–50%；确认时回踩量中位数 / SOS 量 `≤ 0.65` 且 / 前 20 根中位量 `≤ 0.90`，并突破此前最多 3 根局部高点 | 产生 `lps_shallow_standard`；这是独立路径。经典/浅候选破位或到期均结束跟踪，浅 LPS 失效价为 Creek。 |
| EVR | `EVR_BULLISH_ABSORPTION` | 量 / 前 20 根中位量 `≥ 1.8`，价格结果 `≤ 0.5 ATR`，靠近 support，且 `CLV ≥ 0.60` | 低位吸收证据，只观察，不产生买入 Entry。 |
| EVR | `EVR_BEARISH_DISTRIBUTION` | 同样高 effort、低 result，但靠近 resistance 且 `CLV ≤ 0.40` | 高位派发证据，不应被解释为多头信号。 |

其中 `CLV = (close - low) / (high - low)`；越接近 1 表示收盘越靠近日内高点。所有事件均以
闭合日 K 计算。事件 ID 为 `symbol:event_type:detected_date`，同一条事件链用 `parent_event_id`
关联，避免滚动重算时每天制造一条新的 LPS。

确认前 Test 的 RVOL20 使用当前日之前最近 20 个正数、有限成交量的有效日中位数；不足 20 个则无法通过量能条件。固定参考支撑与 ATR 来自 Spring 的冻结区间，TR 则包含相对昨收的跳空。`spring_test_*` 配置独立控制 Test 负面过滤，与 LPS 共用指标和过滤公式，参数互不影响。跌停直接排除；放量弱跌（down ATR≥1、CLV≤0.3、RVOL20≥1.5）、大幅弱跌（down ATR≥1.5、CLV≤0.3）、极端下跌（down ATR≥2.5）只拒绝当天 Test。诊断保存两种相对 Spring 波幅比例及全部条件结果。完整前后对照见 [确认前 Test 优化验证](../research/wyckoff-spring-test-20261129.md)。

### 列表信号展示（2026-11-29）

策略表格、自选表格和自选卡片统一通过 `frontend/src/lib/wyckoffSignals.ts` 合并事件状态与 Entry。相同 `event_id` 只展示一个当前阶段标签，经典 LPS 的 `lps_standard` 与 `lps_classic_standard` 作为同一输出；研究变体不额外生成正式标签。不同事件仍分别展示，标签中的“11-23起”表示事件检测起始日，悬停查看 Test、确认和信号日期，避免把新候选与旧事件确认混为一谈。

例如 603598 在 11 月 27 日显示“Spring · 保守确认（11-23起）”及“Spring · 候选（11-27起）”，前者关联 11 月 26 日的有效 Test。`TEST_VALID` 明确展示为“Test有效”，历史 `SPRING_TEST_CANDIDATE` 为“Test观察”；LPS 的 `SUPPLY_TEST` 为“供应测试通过”，经典与浅 LPS 保持区分。SOS 展示“突破观察 / 结构确认”，两者均用中性观察色，与 K 线图一致。

失效事件不因残留 Entry 或兼容别名重新展示。旧缓存缺少事件 ID 时，仅按可确认的类型与阶段合并；不能归属到具体事件的确认方式不强行分配给多个事件。旧漏斗的 Spring/SOS/LPS/EVR 继续带“旧”前缀，技术指标与 CZSC 信号保持各自含义。图表原已按里程碑日期展示且不叠加 Entry 标签，本轮未修改；后端识别、选股、事件创建和状态流转也未修改，无需重算行情或清空策略缓存。

### 个股详情区间解释（2026-11-30）

详情图的常驻 Wyckoff 支撑/中轴/阻力线表示所选截止日仍合格的**当前区间**。SOS、LPS 等历史事件使用各自检测时冻结的区间；当前区间失效或质量不达标，不会删除已经建立的事件链。点选事件后，图上临时显示该事件冻结的支撑和 Creek，并在诊断中列出区间建立日期、质量及父 SOS；没有当前区间时可查看各窗口拒绝原因。经典与浅 LPS 的初始候选统一标为“回踩观察（未确认）”，供应测试和转强确认继续分级展示。这些改动只调整证据展示，不改变信号规则、正式入选或 Entry 计算。

### V2 P0 实现记录和研究回测

以下为 **2026-09-06 P0 历史记录**；当时保持 `parallel_diagnostics`。当前正式接线与规则以本文开头及 V2 表为准。

- Test 和 LPS 的双基准成交量、Test 相对冻结支撑的位置约束、Spring 三分类均在
  `backend/app/wyckoff/v2/config.py` 集中配置；业务代码不含散落的研究阈值。
- `TradingRangeSnapshot` 会冻结 event 当时的 support、Creek、ATR、容差与区间质量；Spring、SOS、
  LPS 的事件和 Entry 都可回溯到这些冻结值及其 parent event。
- `backend/app/wyckoff/v2/backtest.py::run_event_backtest` 可对完整历史 OHLCV 回放，按
  `spring_aggressive`、`spring_standard`、`spring_conservative`、`lps_standard` 分别输出
  T+1/3/5/10/20 收益、MFE、MAE、正收益率（定义为 `return > 0`）、均值/中位数/P25/P75/标准差、
  Profit Factor 与 Spring 后续状态。日线信号在收盘后才可知，故统一按
  **下一交易日开盘价**入场；T+N 仍以信号日计，T+1 即下一交易日收盘。报告明确标示尚未计入手续费、
  滑点和涨跌停不可成交处理。每个 Entry 的每个观察周期还单列 `invalidation_hit_rate`，即该周期内是否
  触及该 Entry 冻结失效价；它与“收益为负”的失败定义分开报告。它只产生研究报告，不影响选股。
- 全市场研究使用 `backend/scripts/run_wyckoff_v2_research.py`。脚本从前复权
  `kline_daily_enriched` 读取数据，按 symbol 小批加载，再交给 `run_event_backtest_frames` 逐只回放，
  不会构造全市场 Pandas 字典而耗尽内存。示例：
  `uv run --frozen python scripts/run_wyckoff_v2_research.py --start 2025-09-05 --end 2026-09-04 --batch-size 100`。
  报告只写入 `data/research/`，不改策略缓存或参数。

#### 2025-09-05 至 2026-09-04 一年全市场研究结果

这是 **range_id / 基准 / taxonomy 升级前的历史基线**：2026-09-06 曾用上述脚本在 5,556 只股票上完成一次前复权日线回放，报告保存为
`data/research/wyckoff_v2_event_backtest_2025-09-05_2026-09-04.json`。所有 Entry 均在信号日后的
下一交易日开盘入场；未计手续费、滑点、涨跌停不可成交，也未相对基准或随机样本做超额收益比较，因而
**不能据此直接形成实盘策略**。此外，本次使用的是当前重建的前复权价格；下一轮严格样本外研究须按
交易日可得的复权因子重建 point-in-time 价格序列，以排除公司行为调整带来的潜在前视影响。

| Entry | 样本数 | T+1 平均收益 / 胜率 / 失效价触发 | T+5 平均收益 / 胜率 / 失效价触发 | T+20 平均收益 / 胜率 / 失效价触发 |
|---|---:|---|---|---|
| `spring_aggressive` | 5,469 | `0.03% / 47% / 4%` | `0.27% / 49% / 31%` | `1.44% / 51% / 59%` |
| `spring_standard` | 963 | `-0.07% / 42% / 2%` | `-0.15% / 44% / 25%` | `1.43% / 49% / 57%` |
| `spring_conservative` | 589 | `0.27% / 47% / 1%` | `0.43% / 49% / 15%` | `2.47% / 53% / 42%` |
| `lps_standard` | 50 | `0.56% / 60% / 0%` | `-1.61% / 41% / 18%` | `-3.65% / 33% / 57%` |

`Spring` 状态链的失败率为 `77.62%`（5,469 个 Spring 中 4,245 个在后续 Test 观察期最终转为
`SPRING_FAILED`），`SOS` 为 `12.13%`，`LPS` 为 `60.05%`。这不是“次日交易亏损率”：例如激进
Spring 的 T+1 收益胜率约 47%，但在随后观察期仍可能跌破 Spring 失效价。界面和评估必须分别呈现
“收益为负”“触及失效价”“事件状态失败”，禁止把三者混为一个“失败率”。

这次基线样本的结论是：激进 Spring 不应升级为默认买点；确认型 Spring 也尚未证明出扣除交易成本后的
稳定超额收益；LPS 样本过少且中期表现为负。下一轮应先加入交易成本、涨跌停/停牌不可成交及基准超额
收益，再用多个不重叠年份做样本外验证，之后才讨论调整识别阈值或正式接入选股。
- `run_parameter_grid` 只接受调用方显式提供的小范围参数候选，用于比较触发数、收益、MFE、MAE
  和状态分布；它不自动选择“最优”阈值，也不修改默认配置。

### V2 研究服务、事件唯一性与回测 API

`backend/app/wyckoff/v2/research_service.py` 是唯一的长期回测执行入口。它运行在后台线程，按 100 个
symbol 的 Parquet 批次加载，避免把全市场历史同时转换为 Pandas；它和正式 `StrategyEngine` 没有依赖关系。
回测开始前额外读 220 个自然日前置行情建立 Range，但只统计请求日期范围内发生的 Entry。结果持久化于
`data/research/wyckoff_v2/runs/<run_id>/`：`manifest.json`（状态）、`summary.json`（聚合报告）、
`events.json`（事件）和 `events.csv`（导出）。服务重启会将未完成任务标为 FAILED，不会伪造成功。

Range 每日重放时以 `support`、`resistance/Creek` 的 ATR 距离（各不超过 1 ATR）以及时间窗口重叠度
（至少 60%）匹配；满足条件即复用同一 `range_id`。Spring/SOS/LPS 同时保留稳定的 `event_id`、
`parent_event_id` 和 `range_id`。同一 symbol + range 的活动 Spring 链不会因滚动重算每天重复新建；
回测报告还输出 unique ranges、每 symbol/range 的事件数、5/10 日重复事件数与重复事件率。

Spring 不再有一个含混的“失败率”。报告中的 `spring_outcomes` 明确互斥为：
`HARD_INVALIDATION`（触及冻结失效价）、`TEST_TIMEOUT`（观察期未出现 Test）、`TEST_REJECTED`
（出现回测行为但供应测试未达标）、`NO_FOLLOW_THROUGH`（有效 Test 或回测候选在观察期内未获后续确认）和
`CONFIRMED`。它们分别衡量结构失效、等待不足、Test 质量和确认不足，绝不可与负收益率混称。

HTTP API：

- `POST /api/wyckoff/v2/backtest/run`：`start_date`、`end_date`、`entries`、`benchmark`、`horizons`、
  `force_recompute`，立即返回 `{run_id,status}`；
- `GET /api/wyckoff/v2/backtest/{run_id}`：RUNNING/SUCCESS/FAILED、进度、处理 symbol 数与耗时；
- `GET /api/wyckoff/v2/backtest/{run_id}/summary`：聚合报告；
- `GET /api/wyckoff/v2/backtest/{run_id}/events?offset=0&limit=100`：事件分页；
- `GET /api/wyckoff/v2/backtest/{run_id}/export`：CSV。

相同 V2 配置、日期、Entry、universe、benchmark、horizons 与 `ENGINE_VERSION` 会生成同一
`config_hash`；SUCCESS 结果在 `force_recompute=false` 时直接复用。代码版本包含在 hash 中，因此旧引擎
报告不会被新引擎误用。`all_a` 是逐信号日全 A 等权的实际 `D+1 open → T+N close` 横截面收益；
`000300.SH` 是项目本地指数行情的沪深 300 基准。超额收益为股票绝对收益减同日期、同持有期基准收益，
从不使用未来日期构造信号。

前端入口为 **回测 → Wyckoff V2**。当前页面及 API 默认支持七类主要 Entry：`spring_aggressive`、`spring_standard`、`spring_conservative`、`spring_test_confirmed`、`spring_direct_confirmed`、`lps_classic_standard`、`lps_shallow_standard`。可选日期、基准和强制重算，显示后台进度、
各期限均值/中位数/正收益率/超额收益、MFE/MAE/Profit Factor、Spring 分类、事件和 CSV。页面固定标注
“研究回测，不影响正式选股结果”，指研究任务只写研究归档、不改策略缓存或参数；正式选股仍会消费共享 V2 引擎的当日事件。

#### 2023-09-01 至 2026-08-14 三年全市场 V2 报告

以下为当时四类 Entry 的旧版本基线，未按 2026-11-28 的新 Spring 确认和 LPS 修复规则重算。

运行 ID 为 `e32e05d2b07d4c238a2e48fa9637b00e`，完整可复现报告位于
`data/research/wyckoff_v2/runs/e32e05d2b07d4c238a2e48fa9637b00e/summary.json`，事件明细和 CSV 位于同目录。
共回放 5,543 只股票、26,000 个事件、5,194 个有事件股票和 17,928 个独立 Range；每 symbol 事件数中位数 4、最大 23，
5/10 日重复事件为 741/1,125，10 日重复率为 4.33%。

| Entry | 样本 | T+1 平均 / 超额 / 正收益率 | T+5 平均 / 超额 / 正收益率 | T+20 平均 / 超额 / 正收益率 |
|---|---:|---|---|---|
| Aggressive Spring | 11,682 | `0.01% / -0.03% / 46.2%` | `0.27% / -0.14% / 46.8%` | `1.09% / -0.48% / 48.4%` |
| Standard Spring | 2,491 | `-0.04% / -0.06% / 44.3%` | `-0.22% / -0.15% / 44.5%` | `1.04% / -0.03% / 47.1%` |
| Conservative Spring | 1,666 | `0.05% / -0.01% / 45.8%` | `0.45% / 0.05% / 47.5%` | `2.15% / 0.81% / 48.9%` |
| V2 LPS Confirmed | 315 | `0.25% / 0.14% / 48.9%` | `1.16% / 0.42% / 48.9%` | `0.68% / -0.20% / 46.2%` |

Spring 后续状态为 HARD_INVALIDATION 49.09%、TEST_TIMEOUT 2.66%、TEST_REJECTED 32.76%、
NO_FOLLOW_THROUGH 1.02%、CONFIRMED 14.48%。这支持“Test 降低风险”的研究方向，但不能证明可直接交易：
保守 Spring 虽然在 T+5/T+20 平均超额为正，正收益率仍低于 50%，且本报告未计手续费、滑点、涨跌停和停牌。
该历史回测报告形成时，四类 V2 Entry 均保持研究诊断。当前正式漏斗已把 L1 当日新检测或新确认的 Spring/SOS/LPS 事件与 L3 并集纳入候选；这属于后续选股规则变更，不能把上述回测结果直接当成新规则的绩效验证。

#### Historical L3 与 Legacy LPS 的数据前提

前复权行情 schema 只有 OHLCV/amount/turnover 等逐日字段，不含逐日行业快照；
`data/metadata/tushare_sector_map.json` 是 Tushare `stock_basic` 的**当前**行业映射。因此将它倒灌到
2023/2024 的 L3 会违反 point-in-time 要求。项目现已支持按交易日保存 TDX 行业成员快照，但只能覆盖实际落盘且校验通过的日期，不能推导更早的历史。直连当前成分与前日快照的差异日期是首次观察日期，不是上游公布的历史生效日。详见 [TDX Sector / RS / Wyckoff 路径](../implementation/tdx-sector-rs-wyckoff.md)。

`historical_l3` 和 Legacy LPS 对照必须先确认整个目标期都有当日可得的行业/概念、元数据和行情，再逐日重放 L1/L2/L3。缺少快照的日期应明确不可用，不能使用当前成员填补后报告历史收益。

结果行中的 `wyckoff_signals` 放 V2 实际 Entry；`wyckoff_v2_events` 显示当日事件里程碑，另提供 `wyckoff_v2_entries`、`wyckoff_v2_active_event` 及冻结区间/失效价。旧 L4 形态触发保存在 `wyckoff_legacy_signals`。

详情图按 `detected_at`、`test_candidate_at`、`tested_at`、`confirmed_at`、`invalidated_at` 分别显示检测、回测候选、回测有效、需求确认和失效，不把确认回写到检测日。检测/候选为观察标记，有效 Test 和确认沿用入场样式；旧 L4 标记带“研究”前缀。图表样式和 Entry 名称尚不表示区域及盈亏比已满足。

### V2 P1 研究变体与当前主要 Entry

P1 最初增加独立实验观察层；当前经典/浅 LPS 及两种新增 Spring 确认已成为页面可选的主要 Entry。其余 Demand Confirmation、SOS retention 等仍用于并行比较，不由实验结果自动选择正式阈值。

- 每个 Spring 会冻结 Range、当日量价和背景特征（Range age/width/drift/quality/边界稳定性、penetration/reclaim、CLV、wick、量能分位、20/60/120 日收益、均线斜率与位置）。有效或被拒的 Test 也会写入 delay、深度、量能、spread、CLV 等特征。回测按最终 Spring 状态输出这些特征的 mean/median/p25/p75，用于描述性比较而非 ML 或硬筛选。
- Demand Confirmation 保留 `close > Test high` 基线，并并行发出 ATR、CLV、Volume、CLV+Volume 和完整 Test 结构 swing-high 变体。另提供 `SPRING_TEST_REBOUND`、`SPRING_DIRECT_CONFIRM` 对应新确认路径；可在 Experiment Matrix 多选比较，不自动选择最优规则。
- LPS 现在分为 `lps_classic_standard`（原 P0 `lps_standard` 作为兼容别名）和独立的 `lps_shallow_standard`。Shallow 要求确认 SOS 后不回旧 Range、已有最小有效 impulse、20%-50% 配置化回撤、双口径缩量和后续局部转强；它不是放宽 Classic Creek retest。
- 每次研究运行都会聚合 `TRADING_RANGE → SOS_DETECTED → SOS_HELD → SOS_CONFIRMED → Classic/Shallow candidate → SUPPLY_TEST → confirmed`，以及 `NO_PULLBACK`、`SOS_NOT_HELD`、`CREEK_INVALIDATED`、回撤/缩量失败等拒绝原因。这样 LPS 样本数低可以在报告中逐层定位，而不是凭肉眼估计。
- API 请求可传 `experiment_variants`，所有核心结果仍以 next-trading-day open 进入、按 T+N close 评估。页面默认请求 T+1 至 T+30，并提供 `report.md`、事件 CSV 和事件明细。报告还按请求时间段前 70% / 后 30% 做不随机打乱的时间切分，并以沪深 300 的当日已闭合 60 日收益标记 `BULL/SIDEWAYS/BEAR`（数据不足为 `UNCLASSIFIED`）；两者都只是分层输出，不参与筛选或参数选择。报告只是可复现实验快照；它不自动把发现升级为生产参数。

研究任务不做自动选择最优参数、随机切分、历史 L3 回填、机器学习或仓位/交易执行；旧 L4 也未变成正式准入条件。样本外验证应在确定少量待验证变体后按时间段执行，不能把同一历史区间的最佳结果写回默认配置。

### V2 结果缓存和强制重算

日线策略执行后会把最新结果写入 `data/user_data/strategy_cache.json`，用于页面秒开。同一交易日
点击某个已有结果的策略卡片时，前端会优先读取该缓存，因此不会默认发起全量重算。

本轮正式结果版本为 `l1_v2_union_spring_supply_tests_v3`，研究引擎版本为 `v2-preconfirm-supply-test-4`。策略缓存读取及日期归档会校验正式版本；完整分析/逐日区间归档还会按输入、配置及实现源码摘要失效。成功执行单项或批量 Wyckoff 后，前端会失效详情图查询。

使用更新后的代码时，先重启后端，再选定交易日点击“选股”页 **重载**；它会重载策略、清理策略结果缓存并重新执行该日期策略池。行情、成员快照和研究归档不需要手工删除。仅切换日期或打开缓存结果，不等同于验证新代码已执行。本次没有代用户重启服务或全市场重跑。

## 上游删除 Agent 后的复用判断

可直接复用：交易区间和四类结构触发的计算思路。可改造成规则：其 OHLCV/ATR/volume-ratio 特征。只能作为特征：stage_map、quality/trigger score。必须重写：完整 Phase A-E、累积/派发、UTAD/SOW/LPSY、事件序列和多周期语义。不值得迁移：prompt、memory、tool calling、推荐/排名工作流。

## 上游接入建议与后续周期扩展

日K适合筛选成熟区间/SOS风险提示，60/15分钟适合执行级 Spring/LPS，但需保留闭合K、Range建立时点、触发时点及随后失效状态。不能把 `Accum_C` 或任一 trigger 当买卖指令。

## Docs First 补充：作者产品设计与动态结构模块的差异

作者 `README.md`/`README_STRATEGY.md` 将系统设计为 L1–L5 漏斗：L4 是微观触发，L5 仍要求 AI 复核、跨日 `VALIDATED`（兼容值 `confirmed`）与 OMS 允许的次日开盘区间。因此“检测出 Spring”不是作者定义的可交易结论。

源码进一步收紧了这一点：`core/wyckoff_structure.py::build_structure_shadow` 返回 `mode='observation_only'` 和 `affects_formal_selection=False`；`workflows/funnel_layers.py::_structure_shadow` 仅比较它与 formal triggers。也就是说，动态 Trading Range/Spring/SOS/LPS/EVR 已是确定性**诊断**，但截至 reference 当前版本尚未提升为正式选股规则。

这一模块仍值得保留为后续研究对象，因为它明确避免当日泄漏：以 `exclude_last=1` 建立可在当日收盘前可见的区间，然后只用最后 K 触发。其 stage 不是完整 Wyckoff Phase：源码仅按价格位置和 spring/lps 输出 `Accum_A`、`Accum_B`、`Accum_C`、`Markup`；文档中的术语不能扩展为已实现的 A–E、Distribution、UTAD 或 SOW/LPSY 算法。
