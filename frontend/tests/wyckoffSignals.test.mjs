import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

function moduleUrl(path) {
  const source = readFileSync(new URL(path, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  })
  const resolved = outputText.replace(/from (['"])(@\/lib\/[^'"]+)\1/g,
    (_, _quote, name) => `from '${moduleUrl(`../src/${name.slice(2)}.ts`)}'`)
  return `data:text/javascript;base64,${Buffer.from(resolved).toString('base64')}`
}
const { getSignals, signalCls, watchlistSignal } = await import(moduleUrl('../src/lib/stock-table.ts'))

const event = (id, event_type, state, detected_at, extra = {}) => ({ event_id: id, event_type, state, detected_at, ...extra })
const entry = (id, entry_type, occurred_at = '2026-11-27') => ({ event_id: id, entry_type, occurred_at })

test('Wyckoff list badges keep the same family and observation colors across pages', () => {
  const cases = [
    ['Spring 观察', 'SPRING_NEUTRAL', 'SPRING_DETECTED', 'sky', true],
    ['Spring', 'SPRING_NEUTRAL', 'SPRING_CONFIRMED', 'sky', false],
    ['Test 观察', 'SPRING_NEUTRAL', 'SPRING_TEST_CANDIDATE', 'violet', true],
    ['Test', 'SPRING_NEUTRAL', 'TEST_VALID', 'violet', false],
    ['SOS 观察', 'SOS', 'SOS_DETECTED', 'rose', true],
    ['SOS', 'SOS', 'SOS_CONFIRMED', 'rose', false],
    ['LPS 观察', 'LPS', 'LPS_CANDIDATE', 'amber', true],
    ['LPS', 'LPS', 'LPS_CONFIRMED', 'amber', false],
  ]
  for (const [label, kind, state, color, observing] of cases) {
    const fromPool = signalCls(watchlistSignal(label))
    const fromStockList = signalCls(getSignals({ wyckoff_v2_events: [event(label, kind, state, '2026-11-30')] })[0])
    assert.equal(fromPool, fromStockList, label)
    assert.match(fromPool, new RegExp(color), label)
    assert.equal(fromPool.includes('ring-1'), observing, label)
  }
})

test('603598: two Spring events produce two badges, with the old confirmation merged', () => {
  const signals = getSignals({
    wyckoff_signals: ['spring_conservative', 'spring_confirm_clv', 'spring_confirm_volume'],
    wyckoff_v2_events: [
      event('old', 'SPRING_NEUTRAL', 'SPRING_CONFIRMED', '2026-11-23', { tested_at: '2026-11-26', confirmed_at: '2026-11-27' }),
      event('new', 'SPRING_NEUTRAL', 'SPRING_DETECTED', '2026-11-27'),
    ],
    wyckoff_v2_entries: [entry('old', 'spring_conservative'), entry('old', 'spring_confirm_clv')],
  })
  assert.equal(signals.length, 2)
  assert.match(signals[0].label, /保守确认.*11-23起/)
  assert.match(signals[1].label, /候选.*11-27起/)
  assert.match(signals[0].title, /Test.*2026-11-26/)
  assert.match(signals[0].title, /确认.*2026-11-27/)
  assert.notEqual(signals[0].key, signals[1].key)
})

test('Test validity is never labelled as final Spring confirmation', () => {
  const signals = getSignals({
    wyckoff_signals: ['spring_standard'],
    wyckoff_v2_events: [event('a', 'SPRING_HIGH_EFFORT', 'TEST_VALID', '2026-11-23', { tested_at: '2026-11-26' })],
    wyckoff_v2_entries: [entry('a', 'spring_standard', '2026-11-26')],
  })
  assert.equal(signals.length, 1)
  assert.match(signals[0].label, /Test有效/)
  assert.doesNotMatch(signals[0].label, /确认|介入/)
})

test('classic LPS entry and compatibility aliases are one confirmation', () => {
  const signals = getSignals({
    wyckoff_signals: ['lps_standard', 'lps_classic_standard', 'lps_classic_swing_high'],
    wyckoff_v2_events: [event('a', 'LPS', 'LPS_CONFIRMED', '2026-11-25', { confirmed_at: '2026-11-27' })],
    wyckoff_v2_entries: [entry('a', 'lps_standard'), entry('a', 'lps_classic_standard'), entry('a', 'lps_classic_swing_high')],
  })
  assert.equal(signals.length, 1)
  assert.match(signals[0].label, /经典LPS.*转强确认/)
})

test('classic and shallow LPS are distinct, even on the same date', () => {
  const signals = getSignals({
    wyckoff_signals: ['lps_standard', 'lps_shallow_standard'],
    wyckoff_v2_events: [
      event('classic', 'LPS', 'LPS_CONFIRMED', '2026-11-25', { confirmed_at: '2026-11-27' }),
      event('shallow', 'LPS_SHALLOW', 'LPS_SHALLOW_CONFIRMED', '2026-11-25', { confirmed_at: '2026-11-27' }),
    ],
  })
  assert.equal(signals.length, 2)
  assert.match(signals[0].label, /经典LPS/)
  assert.match(signals[1].label, /浅LPS/)
})

test('000711 LPS candidate is an observation rather than a confirmed entry', () => {
  const signals = getSignals({ wyckoff_v2_events: [
    event('lps', 'LPS', 'LPS_CANDIDATE', '2026-11-30'),
  ] })
  assert.equal(signals.length, 1)
  assert.equal(signals[0].type, 'neutral')
  assert.match(signals[0].label, /回踩观察（未确认）/)
  assert.doesNotMatch(signals[0].label, /转强确认/)
})

test('SOS structure confirmation stays neutral and distinct from another new SOS', () => {
  const signals = getSignals({ wyckoff_v2_events: [
    event('old', 'SOS', 'SOS_CONFIRMED', '2026-11-26', { confirmed_at: '2026-11-27' }),
    event('new', 'SOS', 'SOS_DETECTED', '2026-11-27'),
  ] })
  assert.equal(signals.length, 2)
  assert.equal(signals[0].type, 'neutral')
  assert.match(signals[0].label, /结构确认.*11-26起/)
  assert.match(signals[1].label, /突破观察.*11-27起/)
})

test('old entry-only caches merge aliases, preserve confirmation paths and ignore experiments', () => {
  const signals = getSignals({ wyckoff_signals: [
    'lps_standard', 'lps_classic_standard', 'spring_direct_confirmed',
    'spring_confirm_clv', 'spring_test_confirmed', 'lps_shallow_standard',
  ] })
  assert.equal(signals.length, 4)
  assert.ok(signals.some(s => /直接转强确认/.test(s.label)))
  assert.ok(signals.some(s => /Test后转强确认/.test(s.label)))
  assert.ok(signals.some(s => /浅LPS/.test(s.label)))
})

test('missing IDs can merge matching legacy entries without merging another phase', () => {
  const signals = getSignals({
    wyckoff_signals: ['spring_conservative'],
    wyckoff_v2_events: [event(undefined, 'SPRING_NEUTRAL', 'SPRING_CONFIRMED', '2026-11-23', { confirmed_at: '2026-11-27' })],
  })
  assert.equal(signals.length, 1)
  assert.match(signals[0].label, /保守确认/)
  const mixed = getSignals({
    wyckoff_signals: ['spring_conservative'],
    wyckoff_v2_events: [event('new', 'SPRING_NEUTRAL', 'SPRING_DETECTED', '2026-11-27')],
  })
  assert.equal(mixed.length, 2)
})

test('duplicate event snapshots and entries do not produce duplicate badges', () => {
  const old = event('a', 'LPS', 'LPS_CANDIDATE', '2026-11-25')
  const confirmed = { ...old, state: 'LPS_CONFIRMED', confirmed_at: '2026-11-27' }
  const signals = getSignals({ wyckoff_v2_events: [old, confirmed, confirmed], wyckoff_signals: ['lps_standard'] })
  assert.equal(signals.length, 1)
  assert.match(signals[0].label, /转强确认/)
})

test('identity-free Entries fold into a unique matching stage without guessing across events', () => {
  const old = event('a', 'SPRING_NEUTRAL', 'SPRING_CONFIRMED', '2026-11-23', { confirmed_at: '2026-11-27' })
  const signals = getSignals({ wyckoff_v2_events: [old], wyckoff_v2_entries: [entry(undefined, 'spring_conservative')] })
  assert.equal(signals.length, 1)
  assert.match(signals[0].label, /保守确认/)
  const two = getSignals({ wyckoff_v2_events: [old, { ...old, event_id: 'b', detected_at: '2026-11-24' }], wyckoff_signals: ['spring_conservative'] })
  assert.equal(two.length, 2)
  assert.ok(two.every(s => /结构确认/.test(s.label)))
})

test('failed event cannot be resurrected by stale entries or aliases', () => {
  assert.deepEqual(getSignals({
    wyckoff_v2_events: [event('a', 'LPS', 'LPS_FAILED', '2026-11-25', { invalidated_at: '2026-11-27' })],
    wyckoff_v2_entries: [entry('a', 'lps_standard')], wyckoff_signals: ['lps_standard'],
  }), [])
})

test('Test observation and LPS supply-test stage are explicit; technical and legacy signals stay distinct', () => {
  const signals = getSignals({
    wyckoff_v2_events: [event('s', 'SPRING_NEUTRAL', 'SPRING_TEST_CANDIDATE', '2026-11-23'), event('l', 'LPS', 'SUPPLY_TEST', '2026-11-25')],
    wyckoff_signals: ['spring'], signal_limit_up: true, czsc_buy_types: ['一买', '一买'],
  })
  assert.equal(signals.length, 5)
  assert.ok(signals.some(s => /Test观察/.test(s.label)))
  assert.ok(signals.some(s => /供应测试通过/.test(s.label)))
  assert.ok(signals.some(s => s.label === '旧 Wyckoff Spring · 观察'))
  assert.ok(signals.some(s => s.label === '涨停'))
})
