# TDX Sector / RS / Wyckoff 路径

## 目标与隔离

通达信路径使用 `data/tdx_board_history_recent` 中已校验的快照，数据可由 Tushare
中转获取最近多日，也可直连 TDX 发布当日 881 行业行情与当前成分。它与原有的
申万/同花顺 Sector / RS 路径并存，不改写冻结的 V1/V1.1 公式，也不重写历史申万成员数据。

Wyckoff 当前（2026-11-28）最终候选为 L3 与 L1 当日有效 V2 信号股的并集，再应用基础过滤；本文件的 TDX 行业输入描述的是 L3 及 Sector/RS 上下文，不代表所有最终候选都经过 L3。Spring 回测观察候选（`SPRING_TEST_CANDIDATE`）、失效事件及往日未变化事件不独立入选。最新信号和工作进度见 [Wyckoff 实施记录](wyckoff-adaptive-range.md)。

行业成员只从 `trade_date == as_of` 的 `tdx_member` 快照读取；没有该日快照时返回空映射，
不会使用较新的成员表回填。历史计算只可使用实际落盘且校验通过的对应日期快照,
不能由最新快照存在推断早期历史可用。

## 完整性校验

### pytdx 直连采集与发布

`backend/app/data_providers/pytdx_boards.py` 将 pytdx 封装为 Provider,
由 `services/pytdx_board_capture.py` 编排采集。在 `backend/` 执行:

```powershell
uv run --frozen python -m scripts.pull_pytdx_boards
# 指定历史交易日 (采集时间仍记录为实际北京时间)
uv run --frozen python -m scripts.pull_pytdx_boards --date 2026-11-23
# 枚举并拉取全部 88 指数日 K
uv run --frozen python -m scripts.pull_pytdx_boards --date 2026-11-24 --full-daily
# 直连通达信拉取全部 881 指数日 K 与当前成分 (仅限北京时间采集日)
uv run --frozen python -m scripts.pull_pytdx_boards --date 2026-11-24 --881-members
```

默认使用应用 `settings.data_dir`, 每次创建独立的
`pytdx_board_observations/<北京时间采集时间>/` 目录。保存四种 `block*.dat`、
`tdxhy.cfg` 原文、板块目录 CSV、成员 CSV/Parquet、行业归属 Parquet 及完成标记
`metadata.json`。`--full-daily` 另存 `index_directory.parquet` 与
`index_daily.parquet`, 按精确日期、代码唯一性及目录覆盖率标记
`index_daily_status`。按服务器 MD5 和长度验证所有文件后才写入; 元数据最后写入。
`--881-members` 自动启用全量 88 日 K, 另存 `index_881_directory.parquet`、
`index_881_daily.parquet`、`index_881_members_current.parquet`。前两者是目标交易日的
精确日期行情, 后者由通达信 MAC 成分接口按 `881xxx` 代码直接查询, 使用可选的
`pytdxdata` 协议客户端, 不经过 Tushare。成分文件只有 `observed_at`，无 `trade_date`；
`index_881_status=complete` 表示采集时 881 目录、日 K、当前成分代码覆盖一致，
不表示历史成员生效日经过验证。采集会查找目标日前最近一个 Tushare 日期快照，
对有重叠的板块生成 `index_881_membership_changes.parquet`；新增和移除行的
`effective_date` 记为目标采集日，并保留前后来源和基线日期。该日期的含义是
“两次来源快照首次观察到差异”，是推定值，不是数据源公布的正式生效日；
只比较两份目录的重叠板块。指定昨天等历史日期时拒绝拉取“当前成分”。
读取采集结果应只接受存在完成标记的目录。连接成功但日 K 探针全失败的节点也会
切换到备用节点; 若所有节点都无法提供日 K, 仍保留首个文件采集成功的观察结果并标记
`daily_status=unavailable`。每个节点使用后都关闭连接。

pytdx 1.72 的 `get_and_parse_block_info` 将整个文件长度用作每片请求长度,
实测导致拼接结果错位。此 Provider 使用底层 `get_block_info`, 每片最多 30,000 字节,
严格检查分片长度、总长度、MD5、二进制记录数和成员代码, 不修改第三方包。

重要边界:

- 成分接口不带正式生效日期, `observed_at` 只是北京时间采集时间,
  `membership_date_verified=false`。完整的同日 881 采集可按观察日发布到
  `tdx_board_history_recent`，但不得据此补造更早日期的成员快照。
- 板块文件不包含 88 指数代码, 名称可能截断, 不按名称拼接旧目录。
  `tdxhy.cfg` 的 T/X 行业分类代码不能冒充 `8810xx`--`8814xx` 指数代码。
- 文件格式每个板块最多 400 名成员, `member_limit_hit` 标识可能截断的记录;
  不能宣称它是全量成员。空板块仍保留在目录中, 跨文件重复板块不合并。
- 日K仅探测代表性 `880301`、`881101` 和上证指数控制样本,
  严格要求返回记录中存在目标日及之前一交易日, 涨跌幅为百分数值、成交额为元、
  成交量为手 (100 股);
  结果不复用 Tushare 未经核对的单位或历史快照契约。
- 直连发布仅包含 `8810xx`--`8814xx` 细分行业，不代表概念、风格和地区均已同步；
  不会改变通用日 K / 实时 Provider 的能力声明。

2026-11-24 实测: 647 个按文件区分的板块条目 (628 个非空),
91,124 条成员关系, 5,670 条行业归属; 59 个板块达到 400 成员上限。
所有文件 MD5 校验通过。旧默认节点虽然可连接并下载文件, 指数 K 线只返回
`20 03` 两字节响应。2026-11-24 找到 `103.251.85.94:7709` 节点,
同一版 pytdx 1.72 能正常读取指数 K 线, 已将其加入默认节点并优先尝试。
该节点当日有效性仍须以实际日 K 探针验证, 不保证长期可用。
这些结果只能证明当天采集到当前文件, 不能证明成员在该交易日生效。

2026-11-24 对前一交易日 `2026-11-23` 再试:
Provider 已按目标日期从最多 800 根日K中寻找当日记录和前一交易日记录,
避免误将最新一根当作昨日。对 `880301`、`881101`、上证指数 `000001`
在 `180.153.18.170:7709`、`180.153.18.172:80`、`119.29.19.242:7709`
的查询全部报解析错误。原始指数 K 线响应体仅 `20 03` 两字节,
不同请求根数得到相同响应。改用可用节点后, `2026-11-23` 的
`880301`、`881101` 和 `000001` 均取得精确日期的日 K 及前收盘,
`daily_status=probe_only`、`daily_probe_errors={}`。落盘于
`data/pytdx_board_observations/20261124T210654127472/`,
其中 `daily_probes.parquet` 有 3 行。`880301` 收盘 1970.62、涨跌幅 -1.4724%;
`881101` 收盘 323.26、涨跌幅 +0.6601%。这只是两个代表性板块探针,
并非全板块昨日行情; 成员文件也不能据此标为昨日生效。

2026-11-24 全量行情实测: `103.251.85.94:7709` 枚举 1,119 个 88 指数
(包含市场统计指数), 均取得当日精确日期的日 K, 无错误; 观察文件在
`data/pytdx_board_observations/20261124T211647678828/`。Tushare 当日正式
`tdx_index` 目录为 609 个板块, 全部被这 1,119 条 pytdx 日 K 覆盖。
两源收盘价最大绝对差约 0.004, 涨跌幅最大绝对差约 0.005 个百分点。
pytdx 的 `vol` 为手、`amount` 为元; Tushare 当日 `tdx_daily` 的数值分别约为
股和万元, 不直接混写。全量 pytdx 文件仍为行情观察, 不携带可验证的当日成员快照。
正式同步器对 2026-11-24 的全板块及细分行业快照均拒绝发布:
`881352.TDX` (IT 设备) 目录声明 66 名成员, 日期成员接口稳定只返回 14 名;
通达信当前成分接口返回 66 名, 但它只代表查询时的成员, 不能自动补成历史
`trade_date=20261124` 快照。因此 Wyckoff 的当日 TDX 成员输入仍不可用,
不得以行情覆盖率代替成员完整性。
同日晚间运行 `--881-members` 后，直连路径在
`data/pytdx_board_observations/20261124T213151214767/` 取得 467 个 881 指数的
当日日 K 和全部 467 个指数的当前成分，15,938 条代码-成分关系、零重复、零错误；
`881352.TDX` 当前返回 66 名成分。该目录的 `index_881_status=complete`。
这不是 Tushare 的日期成员接口结果，也不能外推为 2026-11-23 等历史成员。
同日 Tushare 2026-11-23 细分行业快照覆盖 128 个板块、5,584 条关系；对照 pytdx
的对应 128 个板块，观察到 1 条新增、1 条移除。由于这里是 Tushare 与 pytdx
跨来源比较，变更可能同时包含接口口径差异，effective_date 仅作首次观察日期。
本地另外存在 Tushare 来源的 2026-11-23 细分行业快照 128 板块,
属于 `fine_industry` 范围, 不可当作 pytdx 昨日拉取成功。
完整采集 `20261124T214612151745` 随后经同一日期/目录/行情/成员数量校验发布到
正式仓库：467 个 881 板块、467 条当日行情、15,938 条当前成员关系，范围标记为
`fine_industry`。TDX 轮动接口可读到当日 467 个板块；五日 RS 只有 128 个板块具备
完整的既有历史日行情，不能将其余板块的五日排名当作已补齐。

数据页“拉取最近完整快照”弹窗默认选直连 TDX；该模式发布当日 881 行业快照。
选择 Tushare 中转则拉取最近多个完整快照。数据页“立即同步”在主数据管道完成后
也会直连采集并发布当日 881 行业快照。

- 已校验的细分行业可通过 `POST /api/pipeline/tdx?scope=fine_industry&trade_date=YYYY-MM-DD`
  独立拉取和发布。只发布同日 `8810xx`--`8814xx` 目录、行情与成员, 日期/主键/成员数量
  仍须全部通过校验; 不发布概念、风格和地区数据。目录行的 `snapshot_scope=fine_industry`
  及数据页提示明确限定可用范围。行业发布保留所有其他日期, 不降级已有完整快照。
- 行业快照不能作为全板块同步的断点跳过依据; 后续完整拉取仍会重试该日期, 成功后
  连同范围标记一起替换。概念读取在该日返回空, 不从旧日期回填; 默认关闭概念共振的
  Wyckoff 可正常加载当日行业。此前的选股归档需通过“重新执行”生成新结果。
- 同步跳过已有日期前, 核对当天目录、行情和成员的日期/主键、细分行业目录、
  目录中各板块的行情覆盖及 `idx_count` 与去重成员数量。缺字段、数量不符或
  孤立的 `8810xx`--`8814xx` 成员记录均不算完整, 会重新补齐。
- 成员接口附带的目录外风格/其他指数允许保留, 不冒充细分行业目录缺失。
- 最近交易日发现接口可能在某一天中间截断; 待下载日期按日独立拉取目录,
  不把该发现响应直接作为当天完整目录。全板块快照校验失败时不发布或覆盖该日;
  行业独立发布使用上文单独的范围与校验入口。
- Sector `data_quality.member_history_coverage` 与 RS
  `data_quality.sector_member_history_coverage` 披露整个已加载计算区间及各收益窗口
  的最低成员覆盖率、缺失成员-交易日数和不完整日期。历史覆盖不足时 `status=partial`,
  即使目标日成员齐全也不标成完整。
- 该覆盖口径仍是固定目标日成员篮子, 未改变历史成员比较方式、收益公式或权重。
  缺失可能来自停牌、未上市或漏数, 无明确事实时不自动分类、填零或删除候选;
  已算出的数值保留并带质量标签。Wyckoff 研究上下文透传这些质量信息。
- 此变更不批量重算历史选股归档。旧归档不含新增质量信息, 需要时使用“重新执行”。

## Sector / RS

- TDX 行业共振默认且仅使用 `8810xx.TDX`--`8814xx.TDX` 的细分行业；稳定 ID 仍为
  `tdx_industry:all:<881xxxx.TDX>`。板块代码是计算键，显示名保留为 `名称 [板块代码]`，避免
  重名行业混淆。
- Sector Strength 与 Relative Strength 继续使用既有的个股 enriched 日收益、全市场等权基准、
  窗口、权重、缺日 fail-closed 和动态状态公式；替换的仅是成员关系。
- TDX `idx_type=行业板块` 没有可用的显式层级字段；产品口径明确选择 `8810xx`--`8814xx`
  的细分行业作为唯一行业集合。`8802xx` 地区板块、`8803xx/8804xx` 的平行行业集合均不进入
  行业共振。
- `GET /api/rps/sector-strength` 默认 `source=tdx` 且默认 `kind=industry`。需要旧口径时显式传
  `source=sw_ths`；TDX 返回的 `sector_id` 可直接传给 `/api/rps/relative-strength`。
- 成员快照的质量字段统一使用 `tdx_member_daily_snapshot` 标识数据集，不随实际采集渠道改变。

## Wyckoff

`FunnelConfig.sector_source` 默认是 `tdx`。此时：

1. L3 的行业兜底输入为当日 TDX `8810xx`--`8814xx` 细分行业成员关系；缺少该日细分行业
   快照时 fail-closed，不回退到 `8803xx/8804xx` 或更新日期的成员表。
2. 如果策略显式开启 `use_concept_map`，概念优先输入和热点概念也取自当日 TDX 概念快照与
   TDX 板块行情。
3. Wyckoff 的 Sector / RS 研究上下文走 `rank_tdx_wyckoff_candidates()`。通达信无 SW2/SW3
   层级，故不伪造层级分数，而使用单一扁平行业的原有 `0.40 * Sector + 0.60 * RS` 组合；
   输出 `opportunity_score_basis=tdx_flat_best_context`、`sector_hierarchy_state=TDX_FLAT`。
4. 细分行业集合按设计用于单归属共振；若上游快照意外返回重复归属，L3 仍会保留数据原貌，
   单行研究摘要按 Sector Strength、再按 RS、最后按稳定 ID 选择一个上下文，并标注
   `tdx_context_selection=highest_sector_strength_then_rs`。

显式设置 `sector_source=pytdx` 时，仍只读取目标日北京时间采集且目录、日 K、当前成分
覆盖完整的最新 881 观察目录，按指数代码构成 L3 行业映射；它不读取 Tushare 数据。
概念输入为空；由于当前成分不提供历史成员序列，Sector/RS 研究排名标为
`UNAVAILABLE_CURRENT_ONLY`。默认 `sector_source=tdx` 则读取正式仓库中的同日快照，
可使用已发布的当日 881 成员；历史研究覆盖仍取决于实际保存的各交易日成员和行情。
缺少同日完整采集时行业映射为空，不使用随后日期的成分回填。

将 `sector_source` 设为 `sw_ths` 可恢复原有“同花顺概念优先 + 申万 SW1 行业兜底”路径，
且不会修改 L1/L2/L3 阈值、个股量价计算或正式候选集合之外的逻辑。
