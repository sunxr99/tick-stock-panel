# Wyckoff 观察池

观察池是与用户自选股、正式选股结果分开的持久列表。默认的盘后调度在完成当日数据管道后，通过现有 `screener/run_all` 路径运行正式 Wyckoff 漏斗；策略页的手动运行及自动运行也会更新观察池。仅北京时间当日 15:00 后、最新日线交易日、股票资产、完整标的池的成功结果允许写入。历史日期的运行和研究接口只计算，不写观察池；即使本地最新数据恰好停在几天前，也不会把该历史日写入实际观察池。

正式漏斗仍在全市场计算 L1/L2/L3。V2 检测目标为 L1 股票与有效观察池股票的并集；每只股票只检测一次。观察池额外股票的 V2 结果只用于观察池，不进入正式候选集。完整 V2 回放归档按原有输入签名复用。策略结果归档保存本次观察摘要，重复执行或归档命中均可幂等合并。

存储路径为 `data/user_data/wyckoff_watchlist.json`，使用临时文件加原子替换。顶层 `stocks` 以股票代码为键，每只股票一条记录。基础字段包括 `stock_code`、`stock_name`、`added_date`、`initial_signal`、`latest_signal`、`latest_signal_date`、`signal_price`、`event_id`、`last_check_date`、`status`、`exit_reason`、`observed_trading_days`。`events` 是以 V2 `event_id` 为键的精简事件索引，保留原始检测日、最新阶段、信号日和价格；`latest_detection` 只保存最近一次检测日的新事件摘要，`latest_active_event` 保存当前结构摘要。手动移出只修改状态并保留事件索引，同一事件后续阶段不会重新入池。新的独立事件可开启新观察周期。

Spring 检测、确认前 Test 候选及有效 Test、SOS 检测/确认、LPS 候选/确认会入池。EVR、失败状态及普通诊断不入池。失效状态只结束对应事件；其他有效事件继续观察。单事件自首次检测日起最多观察 `WYCKOFF_WATCHLIST_MAX_TRADING_DAYS` 个交易日，默认 15。期限按策略历史里的实际交易日期计算，重复检测和同一事件后续确认都不刷新起点。缺行情或 V2 计算失败时不更新该股票，也不移出。当前维表没有可靠的退市状态字段，因此不凭维表缺席自动判断退市。

`signal_price` 与当前价格均使用不复权 `raw_close`，信号后涨跌幅为价格简单涨跌，不代表含分红的总回报。行情 `change_pct` 沿用 enriched 的小数制。页面通过 `GET /api/wyckoff/watchlist` 读取；`DELETE /api/wyckoff/watchlist/{symbol}` 手动移出。
