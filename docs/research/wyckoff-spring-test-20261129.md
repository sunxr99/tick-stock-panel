# Spring 确认前 Test 优化与历史验证（2026-11-29）

本次属于 L3 核心规则的局部修改。基线是本轮修改前的工作区 V2 源码快照，包含此前已经存在的 Spring、LPS 与动态区间改动；不是 Git HEAD，也没有回退用户已有改动。阈值是研究初值。样本中识别数量增加，但收益未改善，不能据此称为最优参数。

## 算法对照

| 项目 | 修改前 | 修改后 |
| --- | --- | --- |
| 历史量基准 | 此前 20 根 K 的成交量中位数，不含当日 | 最近 20 个正数、有限成交量的有效日中位数，不含当日；不足 20 个则不通过 |
| 缩量 | RVOL20≤0.8，非低供应 Spring 还需量低于 Spring 日 | RVOL20≤0.8，或 RVOL Spring≤0.6 且 RVOL20≤1.2 |
| Test 低点 | low≥Spring low | low>Spring low；原硬失效容差规则保留 |
| 支撑位置 | close≥冻结 support | close≥冻结 support−0.5×冻结 ATR |
| 支撑附近 | abs(low−support)/冻结 ATR≤1 | 保留 |
| 相对 Spring 振幅 | 振幅≤Spring 振幅×0.8 | 保留，不新增相对 Spring 波幅门槛 |
| 跳空波幅 | 无独立 TR 门槛 | TR/前日 ATR≤1，TR 包含相对昨收的跳空 |
| CLV | ≥0.55 进入 TEST_VALID；否则合格基础测试进入观察候选 | 仅诊断；按用户确认，合格供应测试统一进入 TEST_VALID |
| 负面过滤 | Test 没有对应过滤 | 共用 LPS 指标与公式，使用独立 spring_test 参数；只拒绝当天 Test |
| 后续确认 | 有效 Test 后 close>Test high；另有候选强需求路径及低供应直接确认 | 有效 Test 的确认公式保留；新 Test 统一走此路径；旧候选字段、分支及读取兼容保留 |

负面规则：收盘跌停；down ATR≥1、CLV≤0.3、RVOL20≥1.5 的放量弱跌；down ATR≥1.5、CLV≤0.3 的大幅弱跌；down ATR≥2.5 的极端下跌。down ATR 使用前收与当收之差除以前日 ATR。价格限制继续依赖原始价、日期规则及上游标记，不按固定跌幅猜测。

固定参考支撑与 ATR 来自原 Spring 的区间快照，后续区间和未来确认日 ATR 都不会覆盖它们。诊断新增 RVOL20、RVOL Spring、TR/前日 ATR、TR/Spring TR、振幅/Spring 振幅、支撑容许下限、CLV、负面证据及各条件通过情况。相对 Spring 的两项波幅比例仅记录。

## 状态和范围

`SPRING_DETECTED/WAIT_TEST → TEST_VALID → SPRING_CONFIRMED`，Test 和确认分别记录实际发生日期。当天过滤失败仍等待，只有原来的 Spring low−冻结容差硬失效、等待期到期或 Test 后无跟随等规则才结束原事件。有效 Test 后仍等待最多 10 根 K；确认后不再识别 Test，没有增加确认后 Spring Test。

Spring 检测条件、直接确认条件、有效 Test 后确认公式、SOS、LPS、交易区间识别和正式漏斗算法均未修改。状态提前转为终态可能允许后续再次检测新 Spring，因此总 Spring 事件数可以变化；这不等于修改 Spring 检测条件。正式结果继续消费现有 V2 输出，新 Test 可能使具体入选名单变化，不能承诺名单与旧规则完全相同。

审查发现：原回踩位置由冻结支撑距离和低点关系界定，没有独立要求先反弹再回踩。有效 Test 的最终确认基线只要求后续收盘超过 Test high，未额外强制守住 Test low 或满足全部强需求条件。本次按约束保留这些规则，不扩大修改范围。

## 本地历史对照

按当前股票维表排序后等间隔抽取 200 只，加上指定 603386；仅回放日线不少于 90 根的 193 只，每只最多 320 根，实际数据范围为 2025-04-24 至 2026-11-27。均采用 adaptive 完整顺序回放；两版读取同一份行情。样本来自当前维表，有存活偏差，未做全市场或样本外验证。

基线源码摘要：`d741214d93c683ae73b0b813746ac03e18ff2cdf21762ad0b5c0a78d8dab70d4`。行情摘要：`d6c87dfd3f3a6e6c409974016bab0585f637d13429deff28e1670971faa03bef`。研究 JSON 另记录完整配置与当前实现摘要；原始行情不进入代码库。

| 指标 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 有效 Test（spring_standard） | 125 | 259 |
| Spring 总事件 | 567 | 581 |
| 最终确认 Spring | 128 | 183 |
| 全部 Spring 确认比例 | 22.57% | 31.50% |
| 留足 20 根后续 K 的 Spring 数 | 533 | 545 |
| 上述成熟样本确认比例 | 23.45% | 31.93% |
| 已有有效 Test 的最终确认比例 | 67.20% | 57.53% |
| Spring 至确认平均交易日 | 5.086 | 5.148 |
| Spring 至确认中位交易日 | 4.5 | 4 |

以事件 ID＋Test 日比较：新增 188 条、减少 54 条，净增 134 条。其中 51 个原事件的 Test 日期改变；按是否曾产生有效 Test 比较，137 个事件新增有效 Test、3 个事件不再产生有效 Test，另有 71 条事件与日期完全一致。完整新增、减少及日期变化列表保存在研究 JSON。

| Test 后评价 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 5 日成熟样本数 | 124 | 256 |
| 5 日平均收益 | +0.225% | +0.095% |
| 5 日平均最大不利波动（最低价 MAE） | −4.066% | −4.580% |
| 5 日平均收盘路径最大回撤 | −4.024% | −4.399% |
| 10 日成熟样本数 | 124 | 255 |
| 10 日平均收益 | −0.580% | −0.865% |
| 10 日平均最大不利波动（最低价 MAE） | −6.661% | −7.031% |
| 10 日平均收盘路径最大回撤 | −7.231% | −7.589% |

收益沿用现有研究方法：信号后下一交易日开盘进入，T+5/T+10 收盘评价，前复权价，不含费用、滑点和止损执行。MAE 是期间最低价相对入场价；最大回撤按入场开盘及后续收盘路径计算，不能混称为同一指标。缺少完整未来窗口的信号不进入对应收益统计。

### 条件过滤

计数单位为原观察期内待测事件日；同一天可失败多个条件，不能相加作为独立交易数。两版进入 Test 后停止待测的时点不同，分母也不同。原版 2620 次检查，新版 2071 次检查。

| 失败条件 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 量能未收缩 | 1707 | 1349 |
| 非低供应型量未低于 Spring | 711 | 已并入双路量能规则 |
| 收盘支撑条件 | 636 | 118 |
| Spring 最低价条件 | 492 | 415 |
| 支撑距离 | 673 | 589 |
| 相对 Spring 振幅 | 1258 | 1082 |
| CLV 硬条件 | 1561 | 已取消 |
| TR/前日 ATR | 无 | 748 |
| 负面过滤 | 无 | 33 |

新版负面理由出现次数：放量弱跌 32、大幅弱跌 11、极端下跌 1，同一天可触发多个理由。本地持久日线未提供可靠的历史涨跌停字段，缺失保留未知，没有用固定百分比补造；因此这些统计不能证明跌停排除的历史覆盖率。跌停、无涨跌停、原始价和前复权价隔离由定向规则测试验证。

### Test 次日机会检查

| 次日量价事实 | 修改前 | 修改后 |
| --- | ---: | ---: |
| 有下一交易日记录且成交量为正 | 125 | 259 |
| 次日开盘不高于 Test high | 111 | 249 |
| 次日最高价超过 Test high | 87 | 125 |
| 历史涨停限制状态未知 | 125 | 259 |

这些是日线可验证的机会条件。缺少历史限价和逐笔/分钟成交信息，无法确认排队、开盘可成交性或日内触发顺序，未将其记为实际成交笔数。收益统计也不等于可执行交易回测。

### 603386 截至 2026-11-25

原事件为 11 月 20 日高量 Spring，low=12.74，冻结 support=13.78，冻结 ATR=1.103。11 月 25 日 low=13.16、close=13.20、RVOL20=1.575669、RVOL Spring=0.952183、CLV=0.037736。

当天量能不满足任一路径；close 也低于容许下限 13.2285，TR/前日 ATR=1.029144>1。TR/Spring TR=0.610811，振幅/Spring 振幅=0.572973。Spring 低点保护通过，负面组合过滤未触发（down ATR=0.992714<1）。最终无有效 Test，原事件两版均为 WAIT_TEST，invalidated_at 为空。

## 修改文件与契约

| 文件 | 本轮职责 |
| --- | --- |
| `backend/app/wyckoff/v2/spring_test.py`（新增） | 供应测试纯判定与诊断，无状态写入 |
| `backend/app/wyckoff/v2/config.py` | 双路量能、支撑、TR、Test 独立负面阈值及校验；旧 spring_test_min_clv 字段保留兼容但不再参与判定 |
| `backend/app/wyckoff/v2/lps_rejection.py` | 提取共用负面证据入口；原 LPS 包装函数与默认结果保留 |
| `backend/app/wyckoff/v2/engine.py` | 接入确认前 Test；合格测试统一 TEST_VALID；保存当日诊断 |
| `backend/app/wyckoff/v2/backtest.py` | 保留 Test 限价输入，输出按研究日期过滤的检查明细 |
| `backend/app/wyckoff/v2/research_service.py` | 允许配置 spring_test 参数，研究版本更新 |
| `backend/app/wyckoff/v2/replay_archive.py` | 任一负面过滤启用时将限价字段纳入输入摘要 |
| `backend/app/strategy/engine.py` | 并行 worker 在 Test 过滤启用时保留限价字段；没有修改正式漏斗准入、评分或排序 |
| `backend/app/wyckoff/config.py` | 正式结果版本更新，防止命中旧规则缓存 |
| `backend/tests/test_wyckoff_spring_test.py`（新增） | 量能边界、支撑、低 CLV、负面矩阵、跳空、前缀一致性、状态及参数隔离 |
| `backend/tests/test_wyckoff_v2.py`、`test_wyckoff_v2_backtest.py` | 更新窄幅样本与统一 Test 状态预期；保留确认、硬失效和期限验证 |
| `backend/tests/test_wyckoff_lps_rejection.py` | 两种过滤都禁用时，限价输入才不影响归档摘要 |
| `backend/scripts/compare_spring_test.py`（新增） | 同一行情与原源码快照的只读对照，输出指标与完整变化列表 |
| `docs/strategy/WYCKOFF.md`、`WYCKOFF_SOURCE_MAP.md`、`docs/implementation/wyckoff-adaptive-range.md`、本文 | 更新现行规则、历史记录和验证口径 |

新参数全部在 WyckoffV2Config；研究 API 原有 v2_config 契约可覆盖。Test 参数名为 spring_test_volume_to_spring_max、spring_test_high_effort_volume_to_normal_max、spring_test_close_below_support_atr、spring_test_range_atr_max 及 spring_test_negative_*。LPS 参数继续使用 lps_negative_*，互不覆盖。

正式结果版本为 l1_v2_union_spring_supply_tests_v3；研究版本为 v2-preconfirm-supply-test-4。旧正式缓存和日期归档按版本失效；V2 完整/区间归档继续按配置与源码摘要失效。缓存输入同时覆盖 Test 与 LPS 的限价依赖。没有改数据存储结构、行情、实时监控、观察池写入入口或前端协议。

## 验证与复现

定向测试共 120 项通过：test_wyckoff_spring_test、test_wyckoff_v2、test_wyckoff_lps_rejection、test_wyckoff_v2_backtest、test_wyckoff_range_adaptive、test_strategy_wyckoff_cache、test_strategy_cache、test_screener_cache_api、test_wyckoff_funnel、test_wyckoff_watchlist。本轮 V2 规则、研究脚本和测试文件 Ruff 通过，git diff --check 通过。未修改前端，本轮未重复前端构建。

193 只样本的全部非 Spring 事件（含 SOS、经典/浅 LPS、EVR）逐字段完全一致。正式漏斗回归通过；未执行生产全市场选股，也未更新实际观察池。历史对照只调用仓库读取和纯 V2 计算，研究输出保存在 data/research/wyckoff_spring_test/20261129/，该目录受 Git 忽略；其中 baseline/ 保存旧源码快照，report.json 保存全部变化及摘要。

从 backend 运行：

```powershell
uv run --frozen python scripts/compare_spring_test.py --baseline-dir ../data/research/wyckoff_spring_test/20261129/baseline --as-of 2026-11-27 --symbols 200 --bars 320 --output ../data/research/wyckoff_spring_test/20261129/report-replay.json
```

结论限于规则符合性与这批本地数据。新增 Test 更多，成熟样本整体确认比例提高，但有效 Test 自身的确认比例和未来收益下降、回撤扩大；还需独立样本和真实可成交约束验证，不能宣称策略表现改善。
