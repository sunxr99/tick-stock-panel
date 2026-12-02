import type { WyckoffMultiRange } from '@/lib/api'

const BANDS: Record<string, string> = {
  within_0_5_atr: '高度接近', within_1_atr: '基本接近', within_2_atr: '明显差异', above_2_atr: '较大差异',
}
const SPRING_CONTEXT: Record<string, string> = {
  primary_only_reclaimed: '仅跌破并收回主区间支撑', multiple_reclaimed: '跌破多个周期支撑后均收回',
  partially_reclaimed: '部分支撑已收回，仍有支撑未收回', no_reclaimed_support: '本日无跌破后收回的支撑',
  other_support_reclaimed: '本日跌破并收回其他周期支撑，未跌破主区间支撑',
}
const number = (value: number | null | undefined, digits = 3) => value == null ? '—' : value.toFixed(digits)

export function WyckoffRangeDiagnostics({ context, eventType, selectedWindows = [], onToggleWindow }: {
  context?: WyckoffMultiRange
  eventType?: string
  selectedWindows?: number[]
  onToggleWindow?: (window: number) => void
}) {
  const ranges = context?.ranges ?? []
  if (!ranges.length) return <p className="text-muted">暂无多周期区间诊断；历史记录缺少此快照时，不使用当前区间补填。</p>
  const primary = ranges.find(range => range.is_primary)
  const sos = context?.sos
  const spring = context?.spring
  const overhead = ranges.find(range => range.window === sos?.nearest_overhead_window)
  const below = ranges.find(range => range.window === spring?.nearest_support_window)
  const windowsText = (windows: number[], boundary: 'support' | 'creek') => windows.map(window => {
    const range = ranges.find(item => item.window === window)
    return `${window}日（${number(range?.[boundary])}）`
  }).join('、') || '无'
  return <div className="space-y-2 rounded bg-elevated/40 p-2">
    <p className="text-muted">{eventType ? '事件检测时快照' : '当前检测日区间'}：{context?.as_of}；统一参考 ATR {number(context?.reference_atr)}（截至 {context?.reference_atr_date}）。</p>
    <p>主区间 {primary?.window} 日 · 质量 {number(primary?.quality)} · 支撑 {number(primary?.support)} · Creek {number(primary?.creek)}</p>
    {eventType === 'SOS' && sos && <div className="space-y-1">
      <p className={overhead ? 'text-amber-500' : 'text-secondary'}>{overhead
        ? `最近尚未越过的上方 Creek：${number(overhead.creek)}（${overhead.window}日，质量 ${number(overhead.quality)}）；距检测日收盘 ${number(sos.overhead_distance_atr)} ATR / ${number(sos.overhead_distance_pct, 2)}%`
        : '检测日收盘上方无合格的更长周期 Creek。'}</p>
      <p>高于主 Creek 的更长周期：{windowsText(sos.longer_above_primary_windows, 'creek')}</p>
      <p>收盘已越过：{windowsText(sos.crossed_windows, 'creek')}</p>
      <p>收盘尚未越过：{windowsText(sos.unbroken_windows, 'creek')}</p>
      <p className="text-muted">价格越过边界仅表示价格关系，不代表该周期已满足完整 SOS 条件；收盘等于 Creek 计为尚未越过。</p>
    </div>}
    {eventType?.startsWith('SPRING_') && spring && <div className="space-y-1">
      <p className="text-secondary">{SPRING_CONTEXT[spring.context] ?? spring.context}</p>
      <p>更长周期支撑：{windowsText(spring.longer_support_windows, 'support')}</p>
      <p>最低价跌破：{windowsText(spring.breached_windows, 'support')}</p>
      <p>跌破后收盘收回：{windowsText(spring.reclaimed_windows, 'support')}</p>
      <p className={spring.unreclaimed_windows.length ? 'text-amber-500' : ''}>跌破后仍未收回：{windowsText(spring.unreclaimed_windows, 'support')}</p>
      <p>最近下方支撑：{below ? `${number(below.support)}（${below.window}日）；距离 ${number(spring.support_distance_atr)} ATR / ${number(spring.support_distance_pct, 2)}%` : '无'}</p>
      <p className="text-muted">跌破为最低价严格低于支撑，收回为收盘严格高于支撑；下方支撑仅指检测日收盘下方的合格区间边界。</p>
    </div>}
    <details>
      <summary className="cursor-pointer text-accent">全部合格周期及边界差异（{ranges.length} 个）</summary>
      <div className="mt-2 overflow-x-auto"><table className="w-full whitespace-nowrap text-left">
        <thead className="text-muted"><tr>{['周期 / 主图', '支撑', 'Creek', '质量', '主区间', '支撑差异', 'Creek 差异', '宽度 ATR', '支撑/阻力测试', '区间内比例', '边界来源'].map(label => <th key={label} className="px-2 py-1 font-normal">{label}</th>)}</tr></thead>
        <tbody>{ranges.map(range => <tr key={range.window} className="border-t border-border" title={`${range.window_start} ～ ${range.window_end}`}>
          <td className="px-2 py-1">{onToggleWindow && !range.is_primary ? <label className="flex items-center gap-1">
            <input type="checkbox" aria-label={`主图显示${range.window}日区间`} checked={selectedWindows.includes(range.window)} onChange={() => onToggleWindow(range.window)} />{range.window}日
          </label> : `${range.window}日`}</td>
          <td className="px-2 py-1">{number(range.support)}</td><td className="px-2 py-1">{number(range.creek)}</td>
          <td className="px-2 py-1">{number(range.quality)}</td><td className="px-2 py-1">{range.is_primary ? '是' : '否'}</td>
          <td className="px-2 py-1">{number(range.support_distance_atr)} · {BANDS[range.support_distance_band]}</td>
          <td className="px-2 py-1">{number(range.creek_distance_atr)} · {BANDS[range.creek_distance_band]}</td>
          <td className="px-2 py-1">{number(range.width_atr)}</td><td className="px-2 py-1">{range.support_tests} / {range.resistance_tests}</td>
          <td className="px-2 py-1">{number(range.inside_ratio * 100, 1)}%</td>
          <td className="px-2 py-1">{{ swing: '摆动点', mixed: '单侧分位数回退', quantile: '双侧分位数回退' }[range.boundary_source] ?? range.boundary_source}</td>
        </tr>)}</tbody>
      </table></div>
      <p className="mt-1 text-muted">差异相对主区间：≤0.5 ATR 高度接近，≤1 基本接近，≤2 明显差异，＞2 较大差异。其他周期画线默认关闭，仅作结构诊断。</p>
      <ul className="mt-1 text-muted">{ranges.map(range => <li key={range.window}>{range.window}日：{range.window_start} ～ {range.window_end}</li>)}</ul>
    </details>
  </div>
}
