# WyckoffTradingAgent 迁入源映射

本文件记录上游 `reference/WyckoffTradingAgent/WyckoffTradingAgent-main` 的静态入口与 TSP 接入边界。它不是对上游能力的重新宣称；所有未列为确定性模块的 Agent/LLM 输出都不进入本次领域核心。

更新至 2026-11-28：专用策略后端、全市场上下文、结果缓存和详情图层已接入；TSP 独立 V2 已参与 L1 信号与 L3 的并集准入。旧 structure shadow 仍仅作研究观察，两者不能混称。当前规则见 [WYCKOFF.md](WYCKOFF.md)，工作进度及待实现的区域/RR 买点见[实施记录](../implementation/wyckoff-adaptive-range.md)。

## 完整确定性漏斗入口

上游 `core/wyckoff_engine.py::run_funnel` 是 L1--L4 的组合入口。其输入为：

```text
all_symbols + 每只股票的日线 DataFrame + 基准指数 DataFrame
+ 名称/市值/行业映射
+ 可选概念、概念热度、主题雷达、财务与主题成员映射
-> FunnelResult(L1/L2/L3、触发器、阶段、退出风险、候选条目)
```

因此完整漏斗不能只包装成单股票的 `filter_history` 文件：后者没有全市场 RPS、基准、行业/概念横截面与市值输入。TSP 已由 `wyckoff/funnel.py` 承载领域漏斗，`StrategyEngine._run_wyckoff_funnel()` 装配上下文、扫描独立 V2 并输出最终候选。

## 上游模块与迁入分组

| 分组 | 上游模块 | 用途 | TSP 落点 | 当前状态/边界 |
| --- | --- | --- | --- | --- |
| 基础数学 | `core/_price_math.py` | 日期排序、摆动点、收益/回撤、量价辅助 | `backend/app/wyckoff/_price_math.py` | 已迁入，保留来源与 AGPL-3.0 标注 |
| 市场规则 | `core/cn_boards.py`、`core/limit_move.py`、`core/trend_drawdown_risk.py` | A 股板块波动、ST/涨跌幅语义、回撤风险 | `backend/app/wyckoff/` + TSP instrument 适配 | 三个模块均已迁入并单测；后续接入时仍需逐字段核对 TSP 的板块、名称和原始价口径 |
| L1--L4 | `core/wyckoff_engine.py`、`core/layer2_strength.py` | L1 过滤、八通道、RPS/RS、L3 共振、L4 与阶段/退出 | `backend/app/wyckoff/funnel.py`、`backend/app/strategy/engine.py` | 领域编排与策略装配已接入；通过 TSP 仓库/服务获取标准化输入 |
| 候选与风控参考 | `core/candidate_*.py`、`core/price_targets.py`、`core/main_force_signal.py` | 上游候选条目、排序、风险/目标价、主力特征 | `funnel.py`、`strategy/engine.py` 与 `services/wyckoff_candidate_ranking.py` | 当前使用 TSP 候选及研究排序；不代表已逐一迁入上游模块。结构止损＋目标价＋RR 入场评估尚未实现 |
| 主题/主线参考 | `core/theme_*.py`、`core/mainline_engine.py`、`core/concept_filters.py` | 上游概念热度、主题归一、主线候选 | TSP 行业/概念上下文与 `layer3_resonance.py` | 未将这些上游模块作为独立模块迁入；现有共振依赖 TSP 数据可用性，缺失时明确降级 |
| 动态结构 | `core/wyckoff_structure.py`、`core/wyckoff_events.py` | Trading Range、Spring/SOS/LPS/EVR、简化阶段、可解释事件 | `backend/app/wyckoff/` + 个股分析 API | 两个模块与其配置均已迁入并单测；上游结构信号保持 observation-only，首版不直接变成交易指令 |
| L2 强弱 | `core/layer2_strength.py` | 基准对齐 RS、全市场 RPS、主升/潜伏/吸筹等八通道 | `backend/app/wyckoff/layer2_strength.py` | 已迁入、单测并由策略后端装配全市场上下文；V2 扫描直接使用 L1，不被 L2 通道限制 |
| L3 共振 | `core/wyckoff_engine.py` 的 Layer 3 纯计算段 | 概念优先、行业兜底的共振筛选；板块样本数/强度动态阈值 | `backend/app/wyckoff/layer3_resonance.py` | 已迁入、单测并接入 TSP 映射；TDX 路径的历史能力取决于对应日期快照 |
| 漏斗编排 | `core/wyckoff_engine.py` 的 `run_funnel` 主链 | 一致市场快照下的 L1→L2→L3→L4 编排与结果快照 | `backend/app/wyckoff/funnel.py` | 专用后端、上下文与结果缓存已接入；最终准入由 StrategyEngine 合并 L3 与 L1 当日有效 V2 信号，再应用基础过滤 |
| TSP 独立 V2 | 非上游 structure shadow 的逐文件迁入 | 动态区间、冻结事件链、确认前 Spring Test/需求确认、SOS 与经典/浅 LPS | `backend/app/wyckoff/v2/` | `spring_test.py` 处理供应测试，共用 `lps_rejection.py` 的负面证据但独立参数；正式模式为 `l1_signal_scan`；研究回测单独归档，区域/RR 入场评估待实现 |

## 明确排除

不迁入 `agents/`、`cli/`、`web/`、`desktop/`、`mcp_server.py`、`workflows/` 的调度/写库部分、`integrations/` 的上游数据拉取与 Supabase 访问、LLM prompt/报告、账号/持仓/通知。

`workflows/funnel_layers.py` 只作为上游调用顺序参考：它证明完整路径为 L1 → L2 → L3 → L4 + structure shadow，但不作为 TSP 运行时依赖。

## TSP 适配契约

| 上游输入 | TSP 提供者 | 适配要求 |
| --- | --- | --- |
| 单票 OHLCV | `KlineRepository` / enriched | `date/open/high/low/close/volume/amount`；价格与同一分析窗口保持前复权一致 |
| 全市场历史 | enriched history | 每个 `as_of` 只能读取当日及以前交易日；默认至少 320 个交易日 |
| 基准指数 | `KlineRepository.get_daily_asset(..., asset_type='index')` | 指数代码、交易日与个股窗口对齐；缺失时 L2 RS/大盘依赖项 fail-closed 或显式降级 |
| 名称、市值、ST、板块 | TSP instruments / 元数据服务 | 不从上游文件或外部 SDK取数；单位和历史可得性必须验证 |
| 行业/概念/热度 | TSP 现有扩展数据与服务 | 完整 L3/主线仅在数据存在时启用；不能用空映射伪造“板块共振” |

## 迁入原则

1. 每个复制文件的模块注释写明上游仓库、相对路径、AGPL-3.0 与本地自用范围。
2. 迁入目录只允许依赖 pandas、numpy 和 TSP 明确提供的 Adapter；禁止直接导入 `core.*`、`integrations.*`、上游 SDK 或云端配置。
3. 首次迁入以保留上游阈值为基线；后续本地优化和正式候选接线必须单独记录，不能声称已经获得收益验证。当前变更与验证范围见实施记录。
4. 任何结构信号都保存 `event_time`、`confirmation_time`、`status` 与证据，且在相同 `as_of` 重放时结果稳定。
