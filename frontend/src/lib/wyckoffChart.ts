import type { ChartMarker, ChartPriceLine } from '@/components/EChartsCandlestick'
import type { WyckoffChartData, WyckoffMultiRange, WyckoffStateInterval } from '@/lib/api'

type Event = NonNullable<WyckoffChartData['v2_events']>[number]
type WyckoffTrack = 'Spring' | 'SOS' | 'LPS'

/** Historical children use their parent's detection snapshot, never today's ranges. */
export function wyckoffMultiRangeContext(data?: WyckoffChartData, eventId?: string): WyckoffMultiRange | undefined {
  if (!eventId) return data?.multi_range
  const event = data?.v2_events?.find(item => item.event_id === eventId)
  if (!event) return undefined
  const parent = event.parent_event_id ? data?.v2_events?.find(item => item.event_id === event.parent_event_id) : undefined
  return (parent ?? event)?.range_diagnostics
}

/** Extra boundaries are opt-in and end at the selected cutoff. Exact duplicate prices share a label. */
export function wyckoffCandidateRangeLines(context: WyckoffMultiRange | undefined, windows: number[], throughDate: string, visibleStart: string): ChartPriceLine[] {
  const grouped = new Map<string, ChartPriceLine>()
  for (const range of context?.ranges ?? []) {
    if (range.is_primary || !windows.includes(range.window) || range.window_end >= throughDate) continue
    const start = range.window_start < visibleStart ? visibleStart : range.window_start
    if (start > throughDate) continue
    for (const [boundary, value, color] of [['Creek', range.creek, '#60a5fa'], ['支撑', range.support, '#2dd4bf']] as const) {
      if (!Number.isFinite(value)) continue
      const key = `${boundary}:${value}`
      const previous = grouped.get(key)
      if (previous) {
        previous.label += ` / ${range.window}日`
        if (previous.start && start < previous.start) previous.start = start
      }
      else grouped.set(key, { value, label: `${range.window}日 ${boundary}（诊断）`, color, start, end: throughDate })
    }
  }
  return [...grouped.values()]
}

function intervalTrack(interval: WyckoffStateInterval): WyckoffTrack {
  if (interval.event_type.startsWith('SPRING_')) return 'Spring'
  return interval.kind === 'observation' || interval.event_type.startsWith('LPS') ? 'LPS' : 'SOS'
}

function intervalChainKey(interval: WyckoffStateInterval): string {
  const parent = intervalTrack(interval) === 'LPS' ? interval.parent_event_id : null
  return `${intervalTrack(interval)}:${parent ?? interval.event_id}`
}

function intervalPriority(interval: WyckoffStateInterval): number {
  if (interval.state.endsWith('CONFIRMED')) return 4
  if (interval.state === 'SUPPLY_TEST' || interval.state === 'TEST_VALID') return 3
  if (interval.kind === 'event') return 2
  return 1
}

export interface WyckoffNode {
  id: string
  eventId: string
  eventType?: string
  parentEventId?: string | null
  rangeId?: string
  date: string
  track: WyckoffTrack
  label: string
  milestone: string
  shape: 'emptyCircle' | 'circle' | 'diamond' | 'cross' | 'rect'
  color: string
  offset: number
  groupedEventIds?: string[]
}

/** Show the boundary frozen for the selected event, clipped to the visible chart dates. */
export function wyckoffFrozenRangeLines(events: Event[], eventId: string, throughDate: string, visibleStart: string): ChartPriceLine[] {
  const event = events.find(item => item.event_id === eventId)
  const snapshot = event?.range_snapshot
  if (!event || !snapshot || typeof snapshot.support !== 'number' || typeof snapshot.creek !== 'number'
      || !Number.isFinite(snapshot.support) || !Number.isFinite(snapshot.creek)) return []
  const source = events.find(item => item.event_id === event.parent_event_id) ?? event
  const windowStart = typeof snapshot.window_start === 'string' ? snapshot.window_start.slice(0, 10) : source.detected_at.slice(0, 10)
  const start = windowStart < visibleStart ? visibleStart : windowStart
  if (start > throughDate) return []
  const origin = `${source.event_type} ${source.detected_at.slice(5, 10)}`
  return [
    { value: snapshot.creek, label: `${origin} 冻结 Creek`, color: '#38bdf8', start, end: throughDate },
    { value: snapshot.support, label: `${origin} 冻结支撑`, color: '#14b8a6', start, end: throughDate },
  ]
}

/** Only dated milestones are drawn. The event's final state never labels its earlier bars. */
export function wyckoffTimelineNodes(events: Event[], cutoff: string, intervals: WyckoffStateInterval[] = []): WyckoffNode[] {
  const nodes = new Map<string, WyckoffNode>()
  const timedOut = new Set(intervals.filter(item => item.kind === 'event' && item.cause === 'timeout')
    .map(item => `${item.event_id}:${item.start_at}`))
  for (const event of events) {
    const spring = event.event_type.startsWith('SPRING_')
    if (!spring && event.event_type !== 'SOS' && !event.event_type.startsWith('LPS')) continue
    const eventId = event.event_id
    // IDs are necessary for reliable parent/range association; old incomplete caches stay on the legacy overlay.
    if (!eventId) continue
    const type = spring ? 'Spring' : event.event_type === 'LPS_SHALLOW' ? '浅 LPS' : event.event_type
    const add = (date: string | null | undefined, milestone: string, shape: WyckoffNode['shape'], color: string) => {
      if (!date || date.slice(0, 10) > cutoff) return
      const day = date.slice(0, 10)
      const id = `${eventId}:${milestone}:${day}`
      nodes.set(id, { id, eventId, eventType: event.event_type, parentEventId: event.parent_event_id, rangeId: event.range_id,
        date: day, track: spring ? 'Spring' : event.event_type === 'SOS' ? 'SOS' : 'LPS',
        label: milestone === 'Test' ? 'Test' : `${type} ${milestone}`,
        milestone, shape, color, offset: 0 })
    }
    add(event.detected_at, event.event_type.startsWith('LPS') ? '回踩观察' : '检测', 'emptyCircle',
      spring ? '#f59e0b' : event.event_type === 'SOS' ? '#3b82f6' : '#14b8a6')
    if (event.test_candidate_at !== event.tested_at) add(event.test_candidate_at, 'Test 候选', 'emptyCircle', '#f59e0b')
    add(event.tested_at, 'Test', 'circle', '#22c55e')
    if (event.confirmed_at && event.state.endsWith('CONFIRMED')) add(event.confirmed_at, '确认', 'diamond', '#22c55e')
    const timeout = event.invalidated_at && timedOut.has(`${eventId}:${event.invalidated_at.slice(0, 10)}`)
    const ended = ['TEST_TIMEOUT', 'TEST_REJECTED', 'NO_FOLLOW_THROUGH'].includes(event.state)
    const quietEnd = timeout || ended
    add(event.invalidated_at, timeout ? '观察超期' : ended ? '观察结束' : '失效',
      quietEnd ? 'rect' : 'cross', quietEnd ? '#94a3b8' : '#ef4444')
  }
  for (const interval of intervals) {
    if (interval.state !== 'LPS_OBSERVATION_ENDED' || interval.start_at > cutoff) continue
    const milestone = interval.cause === 'timeout' ? '观察超期' : '观察结束'
    const id = `${interval.event_id}:${milestone}:${interval.start_at}`
    nodes.set(id, { id, eventId: interval.event_id, eventType: interval.event_type, parentEventId: interval.parent_event_id,
      rangeId: interval.range_id, date: interval.start_at, track: intervalTrack(interval),
      label: `LPS ${milestone}`, milestone, shape: 'rect', color: '#94a3b8', offset: 0 })
  }
  const result = [...nodes.values()].sort((a, b) => a.date.localeCompare(b.date) || a.id.localeCompare(b.id))
  // Keep exact x coordinates. Only move within the track vertically.
  const groups = new Map<string, WyckoffNode[]>()
  for (const node of result) {
    const key = `${node.date}:${node.track}`
    const group = groups.get(key) ?? []
    group.push(node)
    groups.set(key, group)
  }
  for (const group of groups.values()) group.forEach((node, i) => {
    node.offset = group.length > 1 ? (i - (group.length - 1) / 2) * Math.min(16, 38 / (group.length - 1)) : 0
  })
  return result
}

const BAND_LABELS: Record<string, string> = {
  SPRING_DETECTED: 'Spring 检测', WAIT_TEST: '等待 Test', SPRING_TEST_CANDIDATE: 'Test 候选',
  TEST_VALID: 'Test 通过', SPRING_CONFIRMED: 'Spring 确认',
  HARD_INVALIDATION: 'Spring 失效', TEST_TIMEOUT: 'Test 观察超期',
  TEST_REJECTED: 'Test 观察结束', NO_FOLLOW_THROUGH: 'Test 后未跟进',
  SOS_DETECTED: 'SOS 检测', SOS_CONFIRMED: 'SOS 确认', SOS_FAILED: 'SOS 观察结束',
  LPS_OBSERVATION: 'LPS 观察窗口', LPS_OBSERVATION_ENDED: 'LPS 观察超期',
  LPS_CANDIDATE: 'LPS 回踩观察', LPS_SHALLOW_CANDIDATE: '浅 LPS 回踩观察',
  SUPPLY_TEST: 'LPS 供应测试', LPS_CONFIRMED: 'LPS 确认',
  LPS_CLASSIC_CONFIRMED: 'LPS 确认', LPS_SHALLOW_CONFIRMED: '浅 LPS 确认',
  LPS_FAILED: 'LPS 观察结束',
}

function bandColor(interval: WyckoffStateInterval): string {
  if (interval.cause === 'timeout' || ['TEST_TIMEOUT', 'TEST_REJECTED', 'NO_FOLLOW_THROUGH', 'LPS_OBSERVATION_ENDED'].includes(interval.state)) return '#94a3b8'
  if (['HARD_INVALIDATION', 'SOS_FAILED', 'LPS_FAILED'].includes(interval.state)) return '#ef4444'
  if (['TEST_VALID', 'SUPPLY_TEST'].includes(interval.state) || interval.state.endsWith('CONFIRMED')) return '#22c55e'
  return intervalTrack(interval) === 'Spring' ? '#f59e0b' : intervalTrack(interval) === 'LPS' ? '#14b8a6' : '#3b82f6'
}

const BAND_COLORS = ['#f59e0b', '#3b82f6', '#14b8a6', '#22c55e', '#ef4444', '#94a3b8']
const INSTANT_END_STATES = new Set([
  'HARD_INVALIDATION', 'TEST_TIMEOUT', 'TEST_REJECTED', 'NO_FOLLOW_THROUGH',
  'SOS_FAILED', 'LPS_FAILED', 'LPS_OBSERVATION_ENDED',
])

function blendBandColor(background: string, foreground: string): string {
  return `#${[1, 3, 5].map(i => Math.round(
    parseInt(background.slice(i, i + 2), 16) * 0.58 + parseInt(foreground.slice(i, i + 2), 16) * 0.42,
  ).toString(16).padStart(2, '0')).join('')}`
}

/** Full-width muted rails share the same category axis as candles and state bands. */
export function wyckoffTimelineRails(dates: string[], color: string) {
  return [{
    id: 'wyckoff-rails', name: 'Wyckoff 轨道', type: 'custom',
    data: dates.flatMap(day => (['Spring', 'SOS', 'LPS'] as const).map(track => ({ value: [day, track] }))),
    animation: false, silent: true, z: 1, clip: true,
    renderItem: (params: any, api: any) => {
      const center = api.coord([api.value(0), api.value(1)])
      const width = Math.abs(api.size([1, 0])[0]) + 0.5
      const x = Math.max(center[0] - width / 2, params.coordSys.x)
      const right = Math.min(center[0] + width / 2, params.coordSys.x + params.coordSys.width)
      if (right <= x) return null
      return { type: 'rect', shape: { x, y: center[1] - 30, width: right - x, height: 60 },
        style: { fill: color } }
    },
    tooltip: { show: false },
  }]
}

/** Paint only server-recorded, inclusive trading-day spans; zoom filters days with the shared x axis. */
export function wyckoffTimelineBands(intervals: WyckoffStateInterval[], dates: string[], cutoff: string, railColor = '#34363b') {
  const bandFills = BAND_COLORS.map(color => blendBandColor(railColor, color))
  const visible = intervals.filter(item => dates.length > 0 && item.start_at <= cutoff
    && item.start_at <= dates[dates.length - 1] && item.end_at >= dates[0])
    .filter(item => !(item.start_at === item.end_at && INSTANT_END_STATES.has(item.state)))
  const bounds = (item: WyckoffStateInterval) => ({
    start: dates.findIndex(day => day >= item.start_at),
    end: dates.findLastIndex(day => day <= item.end_at && day <= cutoff),
  })
  const chains = new Map<string, { start: number; end: number; track: string }>()
  for (const item of visible) {
    const track = intervalTrack(item)
    const key = intervalChainKey(item)
    const { start, end } = bounds(item)
    if (start < 0 || end < start) continue
    const previous = chains.get(key)
    chains.set(key, { track, start: Math.min(start, previous?.start ?? start), end: Math.max(end, previous?.end ?? end) })
  }
  const lanes = new Map<string, number>()
  const heights = new Map<string, number>()
  for (const track of ['Spring', 'SOS', 'LPS']) {
    const laneEnds = [-1, -1, -1, -1, -1]
    const laneOrder = [2, 1, 3, 0, 4]
    const trackChains = [...chains].filter(([, value]) => value.track === track).sort((a, b) => a[1].start - b[1].start)
    for (const [key, chain] of trackChains) {
      const free = laneOrder.find(lane => laneEnds[lane] < chain.start)
      const lane = free ?? laneEnds.indexOf(Math.min(...laneEnds))
      lanes.set(key, lane)
      laneEnds[lane] = chain.end
      const overlaps = trackChains.some(([otherKey, other]) => otherKey !== key
        && other.start <= chain.end && other.end >= chain.start)
      heights.set(key, overlaps ? 10 : 30)
    }
  }
  const cells = new Map<string, { day: string; track: WyckoffTrack; chain: string; intervals: WyckoffStateInterval[] }>()
  for (const interval of visible) {
    const { start: first, end: last } = bounds(interval)
    if (first < 0 || last < first) continue
    const track = intervalTrack(interval)
    const chain = intervalChainKey(interval)
    for (const day of dates.slice(first, last + 1)) {
      const key = `${day}\0${chain}`
      const cell = cells.get(key) ?? { day, track, chain, intervals: [] }
      cell.intervals.push(interval)
      cells.set(key, cell)
    }
  }
  const data = [...cells.values()].map(({ day, track, chain, intervals: active }) => {
    const interval = active.reduce((best, current) => intervalPriority(current) > intervalPriority(best) ? current : best)
    const lane = lanes.get(chain) ?? 2
    const offset = (lane - 2) * 12
    return {
      value: [day, track, offset, BAND_COLORS.indexOf(bandColor(interval)), heights.get(chain) ?? 30], interval, intervals: active,
      itemStyle: { color: bandColor(interval) },
    }
  })
  const escape = (s: string) => s.replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]!)
  return [{
    id: 'wyckoff-bands', name: 'Wyckoff 状态', type: 'custom', data,
    animation: false, z: 5, clip: true,
    renderItem: (params: any, api: any) => {
      const center = api.coord([api.value(0), api.value(1)])
      const width = Math.abs(api.size([1, 0])[0]) + 0.5
      const x = Math.max(center[0] - width / 2, params.coordSys.x)
      const right = Math.min(center[0] + width / 2, params.coordSys.x + params.coordSys.width)
      if (right <= x) return null
      const height = Number(api.value(4))
      return { type: 'rect', shape: { x, y: center[1] + Number(api.value(2)) - height / 2, width: right - x, height },
        style: { fill: bandFills[Number(api.value(3))] ?? bandFills[5] } }
    },
    tooltip: { trigger: 'item', formatter: (params: { data: { interval: WyckoffStateInterval; intervals?: WyckoffStateInterval[] } }) => {
      const items = params.data.intervals ?? [params.data.interval]
      return items.map(item => {
        const label = item.cause === 'timeout' ? `${BAND_LABELS[item.state] ?? item.state}（超期）` : BAND_LABELS[item.state] ?? item.state
        return `${escape(label)} · ${escape(item.start_at)}—${escape(item.end_at)}<br/>事件：${escape(item.event_id)}<br/>区间：${escape(item.range_id)}`
      }).join('<br/><br/>')
    } },
  }]
}

export function wyckoffTimelineSeries(nodes: WyckoffNode[], dates: string[], _compact: boolean, textColor: string,
  tooltipColors = { background: 'rgba(24,24,27,0.96)', border: '#52525b', text: '#fafafa' }) {
  const days = new Set(dates)
  const groups = new Map<string, WyckoffNode[]>()
  nodes.filter(node => days.has(node.date)).forEach(node => {
    const key = `${node.track}:${node.date}`
    groups.set(key, [...(groups.get(key) ?? []), node])
  })
  const escape = (s: string) => s.replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]!)
  const data = [...groups.values()].flatMap(group => {
    // One symbol per trading day and track. Distinct event/range IDs stay in
    // `nodes` for the tooltip and the day diagnostics; no dates are moved.
    const priority = (node: WyckoffNode) => ({ cross: 5, diamond: 4, rect: 3, circle: 2, emptyCircle: 1 })[node.shape]
    const node = group.reduce((best, current) => priority(current) > priority(best) ? current : best)
    return [{
      value: [node.date, node.track], node: { ...node, groupedEventIds: [...new Set(group.map(item => item.eventId))] }, nodes: group,
      symbol: node.shape === 'emptyCircle' ? 'circle' : node.shape === 'cross'
        ? 'path://M-5,-4 L-4,-5 L0,-1 L4,-5 L5,-4 L1,0 L5,4 L4,5 L0,1 L-4,5 L-5,4 L-1,0 Z' : node.shape,
      symbolSize: group.length > 1 ? 22 : 18,
      symbolOffset: [0, 0],
      itemStyle: { color: node.shape === 'emptyCircle' ? 'transparent' : node.color, borderColor: node.color, borderWidth: 2 },
      label: { show: false, color: textColor },
    }]
  })
  return [{
    id: 'wyckoff-events', name: 'Wyckoff 事件', type: 'scatter', data,
    animation: false, cursor: 'pointer', z: 30, clip: true,
    labelLayout: { hideOverlap: true },
    tooltip: { trigger: 'item', backgroundColor: tooltipColors.background, borderColor: tooltipColors.border,
      textStyle: { color: tooltipColors.text, fontSize: 11 },
      formatter: (params: { data: { nodes: WyckoffNode[] } }) => {
        const byEvent = new Map<string, WyckoffNode[]>()
        for (const node of params.data.nodes) byEvent.set(node.eventId, [...(byEvent.get(node.eventId) ?? []), node])
        return (byEvent.size > 1 ? `${byEvent.size} 条关联事件 · 点击查看当日诊断<br/><br/>` : '')
          + [...byEvent.values()].map(items => {
            const first = items[0]
            const labels = [...new Set(items.map(item => item.label))].map(escape).join('、')
            return `${escape(first.date)} · ${labels}<br/>事件：${escape(first.eventId)}`
              + (first.parentEventId ? `<br/>关联 SOS：${escape(first.parentEventId)}` : '')
              + (first.rangeId ? `<br/>区间：${escape(first.rangeId)}` : '')
          }).join('<br/><br/>')
      },
    },
  }]
}

/** Each milestone belongs to the bar on which it became known. */
export function wyckoffEventMarkers(event: Event): ChartMarker[] {
  const isSpring = event.event_type.startsWith('SPRING_')
  const isLps = event.event_type.startsWith('LPS')
  const type = ({
    SOS: 'SOS', LPS: 'LPS', LPS_SHALLOW: '浅LPS',
    SPRING_LOW_SUPPLY: '低量Spring', SPRING_NEUTRAL: '常量Spring', SPRING_HIGH_EFFORT: '高量Spring',
    EVR_BULLISH_ABSORPTION: '吸收', EVR_BEARISH_DISTRIBUTION: '派发',
  } as Record<string, string>)[event.event_type] ?? event.event_type
  const color = isLps ? '#22c55e' : event.event_type === 'SOS' ? '#f59e0b' : '#a78bfa'
  const markers: ChartMarker[] = []
  const add = (date: string | null | undefined, label: string, kind: ChartMarker['kind'] = 'neutral', failed = false) => {
    if (date) markers.push({ date: date.slice(0, 10), label: `V2 ${type} ${label}`, kind, above: !isLps, color: failed ? '#ef4444' : color })
  }
  add(event.detected_at, isLps ? '候选' : event.state === 'OBSERVATION' ? '观察' : '检测')
  if (event.test_candidate_at !== event.tested_at) add(event.test_candidate_at, '回测候选')
  // Older caches stored the supply-Test date in confirmed_at.
  const testedAt = event.tested_at ?? (event.state === 'TEST_VALID' ? event.confirmed_at : null)
  add(testedAt, '回测有效', 'buy')
  if (['SPRING_CONFIRMED', 'SOS_CONFIRMED', 'LPS_CONFIRMED', 'LPS_CLASSIC_CONFIRMED', 'LPS_SHALLOW_CONFIRMED'].includes(event.state)) {
    const label = isSpring && event.research?.confirmation_path === 'direct' ? '直接转强确认' : '确认'
    // SOS confirmation only verifies that price held above Creek; it has no Entry record.
    add(event.confirmed_at, label, event.event_type === 'SOS' ? 'neutral' : 'buy')
  }
  add(event.invalidated_at, '失效', 'neutral', true)
  return markers
}
