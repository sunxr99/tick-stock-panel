import type { Signal } from '@/lib/stock-table'

interface Event {
  event_id?: string
  event_type: string
  state: string
  detected_at?: string
  tested_at?: string | null
  test_candidate_at?: string | null
  confirmed_at?: string | null
  research?: { confirmation_path?: string }
}

interface Entry { event_id?: string; entry_type: string; occurred_at?: string }
interface Stage { family: string; phase: number; label: string; type: Signal['type'] }

const stages: Record<string, Stage> = {
  spring_aggressive: { family: 'Spring', phase: 1, label: '候选（未确认）', type: 'neutral' },
  spring_standard: { family: 'Spring', phase: 2, label: 'Test有效', type: 'neutral' },
  spring_conservative: { family: 'Spring', phase: 3, label: '保守确认', type: 'bull' },
  spring_test_confirmed: { family: 'Spring', phase: 3, label: 'Test后转强确认', type: 'bull' },
  spring_direct_confirmed: { family: 'Spring', phase: 3, label: '直接转强确认', type: 'bull' },
  lps_classic_standard: { family: '经典LPS', phase: 3, label: '转强确认', type: 'bull' },
  lps_shallow_standard: { family: '浅LPS', phase: 3, label: '转强确认', type: 'bull' },
}
const failed = new Set(['HARD_INVALIDATION', 'TEST_TIMEOUT', 'TEST_REJECTED', 'NO_FOLLOW_THROUGH', 'SOS_FAILED', 'LPS_FAILED'])
const legacy: Record<string, Signal> = {
  sos: { label: '旧 Wyckoff SOS · 观察', type: 'neutral', wyckoff: { kind: 'SOS', observation: true } },
  spring: { label: '旧 Wyckoff Spring · 观察', type: 'neutral', wyckoff: { kind: 'Spring', observation: true } },
  lps: { label: '旧 Wyckoff LPS · 观察', type: 'neutral', wyckoff: { kind: 'LPS', observation: true } },
  evr: { label: '旧 Wyckoff EVR · 观察', type: 'neutral' },
}
const canonical = (kind: string) => kind.toLowerCase() === 'lps_standard' ? 'lps_classic_standard' : kind.toLowerCase()
const family = (event: Event) => event.event_type.startsWith('SPRING_') ? 'Spring'
  : event.event_type === 'LPS_SHALLOW' ? '浅LPS' : event.event_type === 'LPS' ? '经典LPS'
    : event.event_type === 'SOS' ? 'SOS' : null

function eventStage(event: Event): Stage | null {
  const name = family(event)
  if (!name || failed.has(event.state)) return null
  if (name === 'SOS') return { family: name, phase: event.state === 'SOS_CONFIRMED' ? 3 : 1,
    label: event.state === 'SOS_CONFIRMED' ? '结构确认' : '突破观察', type: 'neutral' }
  if (name === 'Spring') {
    if (event.state === 'TEST_VALID') return stages.spring_standard
    if (event.state === 'SPRING_TEST_CANDIDATE') return { family: name, phase: 1.5, label: 'Test观察', type: 'neutral' }
    if (event.state === 'SPRING_CONFIRMED') {
      if (event.research?.confirmation_path === 'direct') return stages.spring_direct_confirmed
      if (event.research?.confirmation_path === 'test_rebound') return stages.spring_test_confirmed
      return { family: name, phase: 3, label: '结构确认', type: 'bull' }
    }
    return { family: name, phase: 1, label: '候选', type: 'neutral' }
  }
  if (['LPS_CONFIRMED', 'LPS_CLASSIC_CONFIRMED', 'LPS_SHALLOW_CONFIRMED'].includes(event.state)) {
    return stages[name === '浅LPS' ? 'lps_shallow_standard' : 'lps_classic_standard']
  }
  return { family: name, phase: event.state === 'SUPPLY_TEST' ? 2 : 1,
    label: event.state === 'SUPPLY_TEST' ? '供应测试通过' : '回踩观察（未确认）', type: 'neutral' }
}

const identity = (event: Event) => event.event_id || `${event.event_type}:${event.detected_at ?? ''}`
const rank = (event: Event) => failed.has(event.state) ? 4 : eventStage(event)?.phase ?? 0

function badge(stage: Stage, key: string, event?: Event, occurredAt?: string): Signal {
  const origin = event?.detected_at?.slice(0, 10)
  const dates = [origin && `事件起始：${origin}`,
    event?.test_candidate_at && `Test观察：${event.test_candidate_at.slice(0, 10)}`,
    (event?.tested_at || (event?.state === 'TEST_VALID' ? event.confirmed_at : null)) && `Test有效：${(event?.tested_at || event?.confirmed_at)!.slice(0, 10)}`,
    event?.confirmed_at && event.state !== 'TEST_VALID' && `确认：${event.confirmed_at.slice(0, 10)}`,
    occurredAt && `信号日期：${occurredAt.slice(0, 10)}`,
  ].filter(Boolean)
  return {
    key: `wyckoff:${key}`,
    label: `Wyckoff ${stage.family} · ${stage.label}${origin ? `（${origin.slice(5)}起）` : ''}`,
    type: stage.type,
    wyckoff: {
      kind: stage.label.startsWith('Test') ? 'Test'
        : stage.family === 'SOS' ? 'SOS'
          : stage.family.includes('LPS') ? 'LPS' : 'Spring',
      observation: stage.phase < 3 && stage.label !== 'Test有效',
    },
    title: [...dates, `${stage.family} · ${stage.label}`,
      stage.phase < 3 ? '观察或供应测试阶段，尚未完成结构确认' : stage.family === 'SOS' ? '守住突破结构，不代表入场条件满足' : '规则确认，不代表已经实际成交',
    ].join('；'),
  }
}

/** Event snapshots and Entry policies describe the same chain; merge by its ID.
 * String-only historical caches have no identity, so only merge matching stages.
 */
export function wyckoffSignals(row: Record<string, any>): Signal[] {
  const raw = [...new Set<string>((Array.isArray(row.wyckoff_signals) ? row.wyckoff_signals
    : row.wyckoff_trigger ? [row.wyckoff_trigger] : []).map((kind: unknown) => String(kind).toLowerCase()))]
  const entries: Entry[] = (Array.isArray(row.wyckoff_v2_entries) ? row.wyckoff_v2_entries : [])
    .filter((entry: Entry) => entry && typeof entry.entry_type === 'string' && stages[canonical(entry.entry_type)])
  const events = new Map<string, Event>()
  for (const event of Array.isArray(row.wyckoff_v2_events) ? row.wyckoff_v2_events : []) {
    if (!event || typeof event.event_type !== 'string' || !family(event)) continue
    const key = identity(event)
    if (!events.has(key) || rank(event) >= rank(events.get(key)!)) events.set(key, event)
  }
  const representedKinds = new Set(entries.map(entry => canonical(entry.entry_type)))
  const covered = new Set<string>()
  const result: Signal[] = []
  for (const [key, event] of events) {
    let stage = eventStage(event)
    if (!stage) continue
    const sameStageEvents = [...events.values()].filter(other => {
      const otherStage = eventStage(other)
      return otherStage?.family === stage!.family && otherStage.phase === stage!.phase
    })
    const ownEntry = entries.find(entry => (entry.event_id ? entry.event_id === event.event_id : sameStageEvents.length === 1)
      && stages[canonical(entry.entry_type)].family === stage!.family && stages[canonical(entry.entry_type)].phase === stage!.phase)
    if (ownEntry) stage = stages[canonical(ownEntry.entry_type)]
    else if (!(stage.family === 'Spring' && event.state === 'SPRING_TEST_CANDIDATE')) {
      // Old caches lack structured Entries. A matching phase may refine its label,
      // but must not hide another event's candidate or confirm it prematurely.
      const matching = [...new Set(raw.map(canonical))].filter(kind => stages[kind]?.family === stage!.family && stages[kind].phase === stage!.phase)
      if (matching.length === 1 && sameStageEvents.length === 1) stage = stages[matching[0]]
    }
    covered.add(`${stage.family}:${stage.phase}`)
    result.push(badge(stage, key, event, ownEntry ? ownEntry.occurred_at : undefined))
  }
  const entryBadges = new Map<string, { entry: Entry; stage: Stage }>()
  for (const entry of entries) {
    if (entry.event_id && [...events.values()].some(event => event.event_id === entry.event_id)) continue
    const stage = stages[canonical(entry.entry_type)]
    if (!entry.event_id && covered.has(`${stage.family}:${stage.phase}`)) continue
    const key = entry.event_id || canonical(entry.entry_type)
    const previous = entryBadges.get(key)
    if (!previous || stage.phase > previous.stage.phase) entryBadges.set(key, { entry, stage })
  }
  for (const [key, { entry, stage }] of entryBadges) {
    covered.add(`${stage.family}:${stage.phase}`)
    result.push(badge(stage, key, undefined, entry.occurred_at))
  }
  const rawSeen = new Set<string>()
  for (const kind of raw) {
    const normalized = canonical(kind)
    if (rawSeen.has(normalized)) continue
    rawSeen.add(normalized)
    const stage = stages[normalized]
    if (stage) {
      const matchingEvents = [...events.values()].filter(event => family(event) === stage.family)
      if (representedKinds.has(normalized) || covered.has(`${stage.family}:${stage.phase}`)
        || (matchingEvents.length && matchingEvents.every(event => failed.has(event.state)))) continue
      result.push(badge(stage, normalized))
    } else if (legacy[kind]) result.push(legacy[kind])
  }
  return result
}
