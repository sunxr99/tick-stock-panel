import type { Vp5ObservationFields } from '@/lib/api'
import { fmtPrice } from '@/lib/format'

const POSITIONS: Record<string, string> = {
  BELOW_VAL: '值区下方',
  WITHIN_VALUE: '值区内部',
  ABOVE_VAH: '值区上方',
}

const QUALITIES: Record<string, string> = {
  FULL: '完整',
  PARTIAL: '部分覆盖',
  INSUFFICIENT: '分钟数据不足',
  UNAVAILABLE: '不可计算',
  NOT_COVERED: '未覆盖',
}

function number(value: number | null | undefined, suffix = ''): string {
  return value != null && Number.isFinite(value) ? `${value.toFixed(2)}${suffix}` : '—'
}

function unavailableReason(reason: string | null | undefined): string {
  switch (reason) {
    case 'not_in_research_coverage': return '本次计算未覆盖，候选资格保留'
    case 'insufficient_daily_trading_history': return '不足五个交易日的日线历史'
    case 'missing_as_of_daily_bar': return '缺少截止日的日线，未使用较早窗口冒充'
    case 'minute_coverage_insufficient': return '分钟覆盖不足，未使用日线替代'
    case 'intraday_service_not_supported': return '当前仅支持盘后完整交易日分析'
    default: return '当前数据不足以生成分钟成交分布'
  }
}

export function Vp5Observation({ row }: { row: Vp5ObservationFields }) {
  const quality = row.vp5_quality ?? 'UNAVAILABLE'
  const available = quality === 'FULL' || quality === 'PARTIAL'
  const position = available ? POSITIONS[row.vp5_position ?? ''] : null
  const coverage = row.vp5_minute_coverage_ratio == null
    ? '—' : number(row.vp5_minute_coverage_ratio * 100, '%')
  const detail = [
    `VP5 · ${QUALITIES[quality] ?? '不可计算'}${position ? ` · ${position}` : ''}`,
    `请求区间：${row.vp5_window_start ?? '—'} ～ ${row.vp5_as_of ?? '—'}`,
    `实际分钟日期：${row.vp5_data_start ?? '—'} ～ ${row.vp5_data_end ?? '—'}`,
    `分钟覆盖：${coverage}（${row.vp5_actual_minute_bars ?? '—'}/${row.vp5_expected_minute_bars ?? '—'} 根）`,
    ...(available ? [
      `POC ${number(row.vp5_poc)} · VAH ${number(row.vp5_vah)} · VAL ${number(row.vp5_val)}`,
      `距 VAH：${number(row.vp5_distance_to_vah_pct, '%')} / ${number(row.vp5_distance_to_vah_atr, ' ATR')}`,
      `距 VAL：${number(row.vp5_distance_to_val_pct, '%')} / ${number(row.vp5_distance_to_val_atr, ' ATR')}`,
      `前一交易日迁移：POC ${number(row.vp5_poc_change_1d_pct, '%')} · VAH ${number(row.vp5_vah_change_1d_pct, '%')} · VAL ${number(row.vp5_val_change_1d_pct, '%')}`,
      `前三交易日迁移：POC ${number(row.vp5_poc_change_3d_pct, '%')} · VAH ${number(row.vp5_vah_change_3d_pct, '%')} · VAL ${number(row.vp5_val_change_3d_pct, '%')}`,
      quality === 'PARTIAL' ? '数据存在缺失或异常；迁移数值仅在当前及对比窗口完整时提供。' : '',
    ] : [unavailableReason(row.vp5_unavailable_reason)]),
    '仅描述近期成交位置；不提供高低风险评分或接受状态结论。',
  ].filter(Boolean).join('\n')

  return (
    <div className="mt-1 space-y-0.5 text-[10px] leading-snug" title={detail}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="rounded border border-accent/30 bg-accent/10 px-1.5 py-px text-accent">
          VP5{position ? ` · ${position}` : ''}
        </span>
        <span className={quality === 'FULL' ? 'text-muted' : 'text-amber-600 dark:text-amber-400'}>
          {QUALITIES[quality] ?? '不可计算'}{row.vp5_minute_coverage_ratio != null ? ` · ${coverage}` : ''}
        </span>
      </div>
      {available && (
        <div className="num text-muted">
          POC {fmtPrice(row.vp5_poc)} · VAH {fmtPrice(row.vp5_vah)} · VAL {fmtPrice(row.vp5_val)}
        </div>
      )}
      <details className="text-muted">
        <summary className="cursor-pointer select-none">区间与变化</summary>
        <div className="max-w-sm space-y-0.5 py-1">
          {detail.split('\n').slice(1).map((line, index) => <p key={index}>{line}</p>)}
        </div>
      </details>
    </div>
  )
}
