/**
 * 股票列表共享逻辑(无 JSX)：信号提取、排序取值、不可排序列集合。
 *
 * 自选页与策略页共用，避免两边各维护一份导致口径漂移（历史上策略页 14 个信号、
 * 自选页 13 个，缺一个均线金叉/死叉变体）。
 */
import type { ColumnConfig } from '@/lib/list-columns'
import type { MinuteKlineRow } from '@/lib/api'

// ===== 信号 =====

export type SignalType = 'bull' | 'bear' | 'neutral'

export interface Signal {
  label: string
  type: SignalType
}

/** 信号字段定义：[行字段名, 展示标签, 信号类型] */
export const SIGNAL_FIELDS: [string, string, SignalType][] = [
  ['signal_limit_up', '涨停', 'bull'],
  ['signal_broken_board_recovery', '反包', 'bull'],
  ['signal_volume_surge', '放量', 'neutral'],
  ['signal_ma_golden_5_20', 'MA金叉', 'bull'],
  ['signal_ma_dead_5_20', 'MA死叉', 'bear'],
  ['signal_ma_golden_20_60', '均线金叉', 'bull'],
  ['signal_macd_golden', 'MACD金叉', 'bull'],
  ['signal_macd_dead', 'MACD死叉', 'bear'],
  ['signal_ma20_breakout', '站上MA20', 'bull'],
  ['signal_ma20_breakdown', '跌破MA20', 'bear'],
  ['signal_n_day_high', '60日新高', 'bull'],
  ['signal_n_day_low', '60日新低', 'bear'],
  ['signal_boll_breakout_upper', '布林突破', 'bull'],
  ['signal_boll_breakdown_lower', '布林下破', 'bear'],
]

const WYCKOFF_SIGNAL_LABELS: Record<string, Signal> = {
  // A same-bar Spring recovery has no subsequent supply Test.  Keep it
  // visible for early research, but do not present it as a confirmed buy.
  spring_aggressive: { label: 'Wyckoff Spring · 预警（未确认）', type: 'neutral' },
  spring_standard: { label: 'Wyckoff Spring Test · 标准介入', type: 'bull' },
  spring_conservative: { label: 'Wyckoff Spring · 保守确认', type: 'bull' },
  lps_standard: { label: 'Wyckoff LPS · 标准介入', type: 'bull' },
  sos: { label: '旧 Wyckoff SOS · 观察', type: 'neutral' },
  spring: { label: '旧 Wyckoff Spring · 观察', type: 'neutral' },
  lps: { label: '旧 Wyckoff LPS · 观察', type: 'neutral' },
  evr: { label: '旧 Wyckoff EVR · 观察', type: 'neutral' },
}

const CZSC_BUY_POINT_LABELS: Record<string, Signal> = {
  一买: { label: 'CZSC · B1', type: 'bull' },
  二买: { label: 'CZSC · B2', type: 'bull' },
  三买: { label: 'CZSC · B3', type: 'bull' },
}

/** 从一行数据中提取已命中的信号列表 */
export function getSignals(r: Record<string, any>): Signal[] {
  const builtin = SIGNAL_FIELDS
    .filter(([key]) => r[key])
    .map(([, label, type]) => ({ label, type }))
  // wyckoff_signals holds V2 entries; event badges below separately show
  // today's candidate/confirmation state. Legacy L4 observations stay apart.
  const rawWyckoff = Array.isArray(r.wyckoff_signals)
    ? r.wyckoff_signals
    : r.wyckoff_trigger ? [r.wyckoff_trigger] : []
  const wyckoff = [...new Set(rawWyckoff.map((item: unknown) => String(item).toLowerCase()))]
    .map(trigger => WYCKOFF_SIGNAL_LABELS[trigger])
    .filter((signal): signal is Signal => !!signal)
  const v2Events = (Array.isArray(r.wyckoff_v2_events) ? r.wyckoff_v2_events : [])
    .filter((event: any) => event && typeof event.event_type === 'string')
    .map((event: any): Signal | null => {
      const eventType = String(event.event_type)
      if (!['SOS', 'LPS', 'LPS_SHALLOW'].includes(eventType) && !eventType.startsWith('SPRING_')) return null
      if (['HARD_INVALIDATION', 'TEST_TIMEOUT', 'TEST_REJECTED', 'NO_FOLLOW_THROUGH', 'SOS_FAILED', 'LPS_FAILED'].includes(String(event.state))) return null
      const confirmed = String(event.state).includes('CONFIRMED') || event.state === 'TEST_VALID'
      const label = eventType === 'LPS_SHALLOW' ? 'LPS 浅回踩' : eventType.startsWith('SPRING_') ? 'Spring' : eventType
      return { label: `Wyckoff ${label} · ${confirmed ? '确认' : '候选'}`, type: confirmed ? 'bull' : 'neutral' }
    })
    .filter((signal: Signal | null): signal is Signal => signal !== null)
  const czsc = [...new Set(
    (Array.isArray(r.czsc_buy_types) ? r.czsc_buy_types : [])
      .map((item: unknown) => String(item)),
  )]
    .map(pointType => CZSC_BUY_POINT_LABELS[pointType])
    .filter((signal): signal is Signal => !!signal)
  return [...czsc, ...v2Events, ...wyckoff, ...builtin]
}

/** 信号类型 → tailwind 颜色类 */
export function signalCls(type: SignalType): string {
  if (type === 'bull') return 'text-bull bg-bull/10'
  if (type === 'bear') return 'text-bear bg-bear/10'
  return 'text-accent bg-accent/10'
}

// ===== 排序 =====

/** 不可参与数值/文本排序的内置列 key（渲染为标签/图表，无单一标量值） */
export const UNSORTABLE_KEYS = new Set(['signals', 'candle', 'intraday', 'strategies'])

/**
 * 取一列在某行上的排序标量值。builtin 列按 key 映射到行字段；ext 列走
 * `${configId}__${fieldName}`；不可排序列返回 null。
 */
export function getSortValue(r: any, col: ColumnConfig): any {
  if (col.source.type === 'ext') {
    return r[`${col.source.configId}__${col.source.fieldName}`]
  }
  const key = col.source.key
  switch (key) {
    case 'symbol':        return r.symbol
    case 'price':         return r.rt_price ?? r.close
    case 'pct':           return r.rt_pct ?? r.change_pct
    case 'change_amount': return r.change_amount
    case 'amplitude':     return r.amplitude
    case 'turnover':      return r.turnover_rate
    case 'amount':        return r.rt_amount ?? r.amount
    case 'float_val':     return r.float_shares && (r.rt_price ?? r.close) ? r.float_shares * (r.rt_price ?? r.close) : null
    case 'vol_ratio':     return r.vol_ratio_5d
    case 'annual_vol':    return r.annual_vol_20d
    case 'ma5':           return r.ma5
    case 'ma10':          return r.ma10
    case 'ma20':          return r.ma20
    case 'ma60':          return r.ma60
    case 'high_60d':      return r.high_60d
    case 'low_60d':       return r.low_60d
    case 'rsi6':          return r.rsi_6
    case 'rsi14':         return r.rsi_14
    case 'rsi24':         return r.rsi_24
    case 'macd_dif':      return r.macd_dif
    case 'macd_dea':      return r.macd_dea
    case 'macd_hist':     return r.macd_hist
    case 'kdj_k':         return r.kdj_k
    case 'kdj_d':         return r.kdj_d
    case 'kdj_j':         return r.kdj_j
    case 'boll_upper':    return r.boll_upper
    case 'boll_lower':    return r.boll_lower
    case 'atr14':         return r.atr_14
    case 'vol_ma5':       return r.vol_ma5
    case 'vol_ma10':      return r.vol_ma10
    case 'momentum_5d':   return r.momentum_5d
    case 'momentum_10d':  return r.momentum_10d
    case 'momentum_20d':  return r.momentum_20d
    case 'momentum_30d':  return r.momentum_30d
    case 'momentum_60d':  return r.momentum_60d
    case 'deviate_3d':   return r.deviate_3d
    case 'deviate_10d':  return r.deviate_10d
    case 'deviate_30d':  return r.deviate_30d
    case 'limit_ups':     return r.consecutive_limit_ups ?? 0
    case 'limit_downs':   return r.consecutive_limit_downs ?? 0
    // Wyckoff deliberately keeps the generic score contract empty so an
    // unverified research blend cannot affect formal membership.  Its visible
    // "研究排序" column is nevertheless sortable by the explicitly named
    // research field.
    case 'score':         return r.research_candidate_score ?? r.score
    default: return null
  }
}

/**
 * 分时列排序标量: 最新一根分钟收盘相对昨收的涨跌幅 (小数), 与分时图最后一点同口径。
 * 无分钟数据或昨收缺失时返回 null (排序时排在最后)。
 */
export function getIntradaySortValue(r: any, minuteRows: MinuteKlineRow[] | undefined): number | null {
  if (!minuteRows?.length || !r.prev_close) return null
  const last = minuteRows[minuteRows.length - 1]
  return last.close / r.prev_close - 1
}

// ===== 共享样式 =====

/** 数值单元格统一样式（含 tabular-nums 等宽数字） */
export const NUM_CELL_CLASS = 'num tabular-nums'
