import type { WyckoffChartData } from '@/lib/api'
import type { WyckoffNode } from '@/lib/wyckoffChart'
import { WyckoffRangeDiagnostics } from '@/components/WyckoffRangeDiagnostics'

const LABELS: Record<string, string> = {
  support: '区间支撑', resistance: '区间阻力', creek: 'Creek', atr: '固定参考 ATR', tolerance: '结构容差',
  range_id: '交易区间 ID', window_start: '区间开始', window_end: '区间形成日期', established_at: '区间建立日期',
  selected_window: '区间交易日数', boundary_source: '边界来源', quality: '区间质量',
  rvol20: 'RVOL20', rvol_spring: '相对 Spring 成交量', clv: 'CLV', tr: '真实波幅 TR',
  range_atr: 'TR / 前日 ATR', tr_to_spring: 'TR / Spring TR', spread_to_spring: '波幅 / Spring 波幅',
  reference_atr: 'Spring 固定 ATR', range_support: '原区间支撑', support_floor: 'Test 收盘支撑下限',
  down_atr: '下跌强度 / ATR', close_position: '收盘位置 CLV', relative_volume: '相对历史成交量',
  is_limit_down: '收盘跌停', reasons: '负面过滤原因', negative_reasons: '负面过滤原因',
  rejection_reasons: '未通过条件', missing_metrics: '缺少指标',
  spring_low: 'Spring 最低价', spring_high: 'Spring 最高价', volume_to_sos: '相对 SOS 成交量',
  volume_to_normal: '相对历史成交量', pullback_depth_atr: '回踩深度 / ATR',
}

const RANGE_REASONS: Record<string, string> = {
  INSUFFICIENT_HISTORY: '历史交易日不足', INVALID_PRICE: '价格数据无效', INVALID_ATR: 'ATR 无效',
  INVALID_BOUNDARY: '支撑或阻力无效', WIDTH_ATR: '区间宽度不符合 ATR 限制',
  WIDTH_PCT: '区间宽度占支撑价过大', INSUFFICIENT_TESTS: '支撑或阻力独立测试不足',
  INSIDE_RATIO: '区间内收盘比例不足', DRIFT: '净漂移过大', SLOPE: '趋势斜率过大',
  LOW_QUALITY: '质量分低于门槛',
}

const STATE_LABELS: Record<string, string> = {
  LPS_CANDIDATE: '回踩观察（未确认）', LPS_SHALLOW_CANDIDATE: '浅回踩观察（未确认）',
  SUPPLY_TEST: '供应测试通过（待转强确认）',
  LPS_CONFIRMED: '转强确认', LPS_CLASSIC_CONFIRMED: '转强确认',
  LPS_SHALLOW_CONFIRMED: '浅 LPS 转强确认',
}

function valueText(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'number') return Number.isInteger(value) ? String(value) : value.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (Array.isArray(value)) return value.length ? value.map(valueText).join('、') : '无'
  if (typeof value === 'object') return Object.entries(value).map(([key, val]) => `${LABELS[key] ?? key}: ${valueText(val)}`).join('；')
  return String(value)
}

function Evidence({ values }: { values: Record<string, unknown> }) {
  return <dl className="grid grid-cols-1 gap-x-4 gap-y-1 sm:grid-cols-2">
    {Object.entries(values).map(([key, value]) => <div key={key} className="min-w-0 break-words">
      <dt className="inline text-muted">{LABELS[key] ?? key}：</dt><dd className="inline">{valueText(value)}</dd>
    </div>)}
  </dl>
}

export function WyckoffDiagnostics({ open, onToggle, date, selectedNode, data, loading, error, selectedWindows, onToggleWindow }: {
  open: boolean; onToggle: () => void; date: string; selectedNode: WyckoffNode | null
  data?: WyckoffChartData; loading: boolean; error: boolean
  selectedWindows?: number[]; onToggleWindow?: (window: number) => void
}) {
  const checks = data?.checks ?? []
  const relatedIds = new Set(checks.map(check => check.event_id))
  const selectedIds = new Set(selectedNode?.groupedEventIds ?? (selectedNode ? [selectedNode.eventId] : []))
  const endCauses = new Map((data?.state_intervals ?? [])
    .filter(interval => interval.kind === 'event' && interval.cause)
    .map(interval => [`${interval.event_id}:${interval.start_at}`, interval.cause] as const))
  const events = (data?.v2_events ?? []).filter(event => (event.event_id != null && selectedIds.has(event.event_id))
    || relatedIds.has(event.event_id)
    || [event.detected_at, event.tested_at, event.test_candidate_at, event.confirmed_at, event.invalidated_at].includes(data?.as_of ?? date))
  return <section className="mt-1 rounded border border-border bg-elevated/30 text-[11px]">
    <button type="button" aria-expanded={open} onClick={onToggle} className="flex w-full items-center justify-between px-3 py-2 text-secondary">
      <span>{open ? '▾' : '▸'} Wyckoff 详细诊断</span><span className="font-mono text-muted">{date}</span>
    </button>
    {open && <div className="space-y-3 border-t border-border p-3">
      <p className="text-muted">仅展示截至所选交易日已知的策略结果。单日 Test / LPS 未通过不表示整个结构失效。</p>
      {loading ? <p role="status">当日诊断加载中…</p> : error ? <p role="alert" className="text-danger">当日诊断加载失败，请切换日期后重试。</p> : <>
        {data?.as_of !== date && <p className="text-amber-500">所选日无有效日线，最近可用检测日：{data?.as_of ?? '—'}</p>}
        {data?.status === 'ok' && <article className="space-y-2 rounded border border-border p-2">
          <h4 className="font-medium text-foreground">截至 {data.as_of} 的当前交易区间</h4>
          {data.trading_range ? <Evidence values={{
            window_start: data.trading_range.window_start ?? data.trading_range.range_start,
            window_end: data.trading_range.window_end ?? data.trading_range.range_confirmed_at,
            support: data.trading_range.support, creek: data.trading_range.creek ?? data.trading_range.resistance,
            selected_window: data.trading_range.selected_window, quality: data.trading_range.quality_score,
          }} /> : <p className="text-amber-500">当日无合格的新交易区间。下方历史事件仍使用其检测时冻结的区间。</p>}
          <WyckoffRangeDiagnostics context={data.multi_range} selectedWindows={!selectedNode ? selectedWindows : []}
            onToggleWindow={!selectedNode ? onToggleWindow : undefined} />
          {!data.trading_range && !!data.range_candidates?.length && <details>
            <summary className="cursor-pointer text-accent">查看本日各窗口未通过原因</summary>
            <div className="mt-2 overflow-x-auto"><table className="w-full text-left">
              <thead className="text-muted"><tr>{['窗口', '质量分', '支撑/阻力测试', '未通过原因'].map(label => <th key={label} className="px-2 py-1 font-normal">{label}</th>)}</tr></thead>
              <tbody>{data.range_candidates.map(candidate => <tr key={candidate.window} className="border-t border-border">
                <td className="whitespace-nowrap px-2 py-1">{candidate.window} 日</td>
                <td className="px-2 py-1">{valueText(candidate.quality)}</td>
                <td className="whitespace-nowrap px-2 py-1">{candidate.support_tests} / {candidate.resistance_tests}</td>
                <td className="px-2 py-1">{candidate.rejection_reasons.map(reason => RANGE_REASONS[reason] ?? reason).join('、') || '—'}</td>
              </tr>)}</tbody>
            </table></div>
            <p className="mt-1 text-muted">最低质量分：{valueText(data.config?.adaptive_min_quality)}；支撑和阻力各至少 {valueText(data.config?.adaptive_min_independent_tests)} 次独立测试。</p>
          </details>}
        </article>}
        {!events.length && !checks.length && <p className="text-muted">该交易日没有事件里程碑或已记录的 Test / LPS 诊断。</p>}
        {events.map(event => <article key={event.event_id} className={`space-y-2 rounded border p-2 ${event.event_id != null && selectedIds.has(event.event_id) ? 'border-accent/60' : 'border-border'}`}>
          <h4 className="font-medium text-foreground">{event.event_type} · 截至 {data?.as_of} 状态：{STATE_LABELS[event.state] ?? event.state} <span className="text-muted">({event.state})</span></h4>
          <Evidence values={{ '事件 ID': event.event_id, '关联 SOS 事件': event.parent_event_id,
            '检测日期': event.detected_at, 'Test 通过日期': event.tested_at, '确认日期': event.confirmed_at,
            '失效 / 观察结束日期': event.invalidated_at, '结构保护价': event.invalidation, '事件说明': event.reason }} />
          {event.range_snapshot && <div className="rounded bg-elevated/60 p-2">
            <p className="mb-1 font-medium">此事件使用的冻结交易区间</p>
            <Evidence values={{
              window_start: event.range_snapshot.window_start, window_end: event.range_snapshot.window_end,
              support: event.range_snapshot.support, creek: event.range_snapshot.creek,
              selected_window: event.range_snapshot.selected_window, quality: event.range_snapshot.quality,
            }} />
          </div>}
          {(event.event_type === 'SOS' || event.event_type.startsWith('SPRING_') || event.parent_event_id) && <WyckoffRangeDiagnostics
            context={event.parent_event_id
              ? data?.v2_events?.find(parent => parent.event_id === event.parent_event_id)?.range_diagnostics
              : event.range_diagnostics}
            eventType={event.parent_event_id ? 'SOS' : event.event_type}
            selectedWindows={selectedNode?.eventId === event.event_id ? selectedWindows : []}
            onToggleWindow={selectedNode?.eventId === event.event_id ? onToggleWindow : undefined} />}
          {event.invalidated_at && <p className="text-muted">终止状态：{event.state}。
            {endCauses.get(`${event.event_id}:${event.invalidated_at}`) === 'timeout'
              ? '原因：超过观察期限。' : '引擎未单独记录终止原因时，以该状态为准。'}
          </p>}
          <details><summary className="cursor-pointer text-accent">冻结交易区间及实际指标</summary>
            <div className="mt-2 space-y-2"><Evidence values={event.range_snapshot ?? {}} /><Evidence values={event.metrics ?? {}} /></div>
          </details>
          {!!Object.keys(event.research ?? {}).length && <details><summary className="cursor-pointer text-muted">策略补充证据</summary><div className="mt-2"><Evidence values={event.research ?? {}} /></div></details>}
        </article>)}
        {checks.map((check, index) => <article key={`${check.event_id ?? check.kind}:${index}`} className="space-y-2 rounded border border-border p-2">
          <h4 className="font-medium">{check.kind === 'spring_test' ? 'Spring 确认前 Test' : 'LPS 当日负面过滤'} · {check.date}</h4>
          <p className="break-all text-muted">关联事件：{check.event_id ?? '引擎未记录关联 ID，不与任何 SOS 自动连接'}</p>
          {check.conditions.length > 0 && <div className="overflow-x-auto"><table className="w-full text-left">
            <thead className="text-muted"><tr>{['判断条件', '实际值', '阈值', '结果'].map(label => <th key={label} className="px-2 py-1 font-normal">{label}</th>)}</tr></thead>
            <tbody>{check.conditions.map(row => <tr key={row.key} className="border-t border-border">
              <td className="px-2 py-1">{row.label}</td><td className="px-2 py-1">{valueText(row.actual)}</td>
              <td className="min-w-36 px-2 py-1 text-muted">{row.threshold ?? '未提供'}</td>
              <td className={`whitespace-nowrap px-2 py-1 ${row.passed === false ? 'text-danger' : 'text-secondary'}`}>{row.passed == null ? '仅诊断' : row.passed ? '通过' : '未通过'}</td>
            </tr>)}</tbody>
          </table></div>}
          <Evidence values={Object.fromEntries(Object.entries(check).filter(([key]) => !['conditions', 'checks', 'kind', 'date', 'event_id', 'negative_evidence', 'symbol'].includes(key)))} />
          {check.negative_evidence != null && <Evidence values={{ '负面量价证据': check.negative_evidence }} />}
        </article>)}
        {data?.config && <details><summary className="cursor-pointer text-muted">本次检测实际使用的阈值配置</summary>
          <div className="mt-2"><Evidence values={data.config} /></div>
        </details>}
      </>}
    </div>}
  </section>
}
