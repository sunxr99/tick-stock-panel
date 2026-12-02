import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/lib/wyckoffChart.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
})
const { wyckoffCandidateRangeLines, wyckoffMultiRangeContext, wyckoffEventMarkers, wyckoffFrozenRangeLines, wyckoffTimelineNodes, wyckoffTimelineSeries, wyckoffTimelineBands, wyckoffTimelineRails } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)

test('candidate boundaries default off and clip to the selected historical cutoff', () => {
  const context = { ranges: [
    { window: 20, is_primary: true, support: 10, creek: 12, window_start: '2026-10-20', window_end: '2026-11-24' },
    { window: 60, is_primary: false, support: 9, creek: 13, window_start: '2026-09-01', window_end: '2026-11-24' },
  ] }
  assert.deepEqual(wyckoffCandidateRangeLines(context, [], '2026-11-25', '2026-10-01'), [])
  const lines = wyckoffCandidateRangeLines(context, [20, 60], '2026-11-25', '2026-10-01')
  assert.deepEqual(lines.map(({ value, start, end }) => [value, start, end]), [
    [13, '2026-10-01', '2026-11-25'], [9, '2026-10-01', '2026-11-25'],
  ])
  assert.deepEqual(wyckoffCandidateRangeLines(context, [60], '2026-11-20', '2026-10-01'), [])
  assert.deepEqual(wyckoffCandidateRangeLines(undefined, [60], '2026-11-25', '2026-10-01'), [])
})

test('LPS candidate overlay uses frozen parent SOS and never fills old events with current ranges', () => {
  const current = { as_of: '2026-12-01', ranges: [{ window: 30 }] }
  const frozen = { as_of: '2026-11-25', ranges: [{ window: 60 }] }
  const data = { multi_range: current, v2_events: [
    { range_diagnostics: { as_of: 'legacy-without-id' } },
    { event_id: 'sos', range_diagnostics: frozen },
    { event_id: 'lps', parent_event_id: 'sos', range_diagnostics: {} },
    { event_id: 'old' },
  ] }
  assert.equal(wyckoffMultiRangeContext(data), current)
  assert.equal(wyckoffMultiRangeContext(data, 'sos'), frozen)
  assert.equal(wyckoffMultiRangeContext(data, 'lps'), frozen)
  assert.equal(wyckoffMultiRangeContext(data, 'old'), undefined)
  assert.equal(wyckoffMultiRangeContext(data, 'missing'), undefined)
})

test('identical optional boundaries share a line while retaining the window labels', () => {
  const context = { ranges: [
    { window: 60, support: 9, creek: 13, window_start: '2026-09-01', window_end: '2026-11-24' },
    { window: 90, support: 9, creek: 13, window_start: '2026-08-01', window_end: '2026-11-24' },
  ] }
  const lines = wyckoffCandidateRangeLines(context, [60, 90], '2026-11-25', '2026-07-01')
  assert.equal(lines.length, 2)
  assert.ok(lines.every(line => line.start === '2026-08-01' && /60日.*90日/.test(line.label)))
})

test('000711 LPS observation shows its parent SOS frozen range when current range is absent', () => {
  const snapshot = { window_start: '2026-10-14', window_end: '2026-11-24', support: 3.17, creek: 4.151 }
  const events = [
    { event_id: 'sos', event_type: 'SOS', state: 'SOS_CONFIRMED', detected_at: '2026-11-25', range_snapshot: snapshot },
    { event_id: 'lps', parent_event_id: 'sos', event_type: 'LPS', state: 'LPS_CANDIDATE', detected_at: '2026-11-30', range_snapshot: snapshot },
  ]
  const lines = wyckoffFrozenRangeLines(events, 'lps', '2026-11-30', '2026-11-01')
  assert.deepEqual(lines.map(line => [line.value, line.start, line.end]), [
    [4.151, '2026-11-01', '2026-11-30'], [3.17, '2026-11-01', '2026-11-30'],
  ])
  assert.match(lines[0].label, /SOS 11-25 冻结 Creek/)
  assert.equal(wyckoffTimelineNodes(events, '2026-11-30').find(node => node.eventId === 'lps').milestone, '回踩观察')
  assert.deepEqual(wyckoffFrozenRangeLines(events, 'missing', '2026-11-30', '2026-11-01'), [])
})

test('larger event nodes and full-date rails keep both tracks aligned', () => {
  const dates = ['2026-11-26', '2026-11-27']
  const [rails] = wyckoffTimelineRails(dates, '#34363b')
  assert.equal(rails.silent, true)
  assert.deepEqual(rails.data.map(item => item.value), [
    ['2026-11-26', 'Spring'], ['2026-11-26', 'SOS'], ['2026-11-26', 'LPS'],
    ['2026-11-27', 'Spring'], ['2026-11-27', 'SOS'], ['2026-11-27', 'LPS'],
  ])
  const rail = rails.renderItem({ coordSys: { x: 60, width: 100 } }, {
    value: index => ['2026-11-26', 'Spring'][index],
    coord: () => [85, 80],
    size: () => [50, 0],
  })
  assert.deepEqual(rail.shape, { x: 60, y: 50, width: 50.25, height: 60 })
  assert.equal(rail.style.fill, '#34363b')
  const nodes = wyckoffTimelineNodes([{ event_id: 's1', event_type: 'SPRING_NEUTRAL', state: 'SPRING_DETECTED', detected_at: dates[0] }], dates[1])
  const [events] = wyckoffTimelineSeries(nodes, dates, false, '#fff')
  assert.equal(events.data[0].symbolSize, 18)
  assert.equal(events.data[0].label.show, false)
})

test('timeline never backdates confirmation, deduplicates events, and keeps independent same-day Springs', () => {
  const old = { event_id: 's1', range_id: 'r1', event_type: 'SPRING_NEUTRAL', state: 'SPRING_CONFIRMED', detected_at: '2026-11-23', tested_at: '2026-11-26', confirmed_at: '2026-11-27' }
  const fresh = { ...old, event_id: 's2', state: 'SPRING_DETECTED', detected_at: '2026-11-27', tested_at: null, confirmed_at: null }
  assert.deepEqual(wyckoffTimelineNodes([old, old, fresh], '2026-11-25').map(n => [n.date, n.milestone]), [['2026-11-23', '检测']])
  const nodes = wyckoffTimelineNodes([old, old, fresh], '2026-11-27')
  assert.equal(nodes.length, 4)
  assert.equal(nodes.filter(n => n.date === '2026-11-27').length, 2)
  assert.notEqual(nodes[2].offset, nodes[3].offset)
  assert.equal(nodes.find(n => n.milestone === 'Test').shape, 'circle')
  assert.equal(nodes.find(n => n.milestone === '确认').shape, 'diamond')
  const [series] = wyckoffTimelineSeries(nodes, ['2026-11-27'], false, '#fff')
  assert.equal(series.data.length, 1)
  assert.equal(series.data[0].node.milestone, '确认')
  assert.equal(series.data[0].nodes.length, 2)
  assert.equal(series.data[0].symbol, 'diamond')
  assert.match(series.tooltip.formatter({ data: series.data[0] }), /s1[\s\S]*s2/)
  const otherRange = { ...fresh, event_id: 's3', range_id: 'r2' }
  const [separate] = wyckoffTimelineSeries(wyckoffTimelineNodes([old, otherRange], '2026-11-27'), ['2026-11-27'], false, '#fff')
  assert.equal(separate.data.length, 1)
  assert.equal(separate.data[0].nodes.length, 2)
  assert.match(separate.tooltip.formatter({ data: separate.data[0] }), /s1[\s\S]*s3/)
})

test('LPS keeps its parent and range; expiry is separate from structure failure', () => {
  const events = [
    { event_id: 'l1', parent_event_id: 'sos1', range_id: 'r1', event_type: 'LPS', state: 'LPS_FAILED', detected_at: '2026-11-23', invalidated_at: '2026-11-25' },
    { event_id: 's1', event_type: 'SPRING_HIGH_EFFORT', state: 'TEST_REJECTED', detected_at: '2026-11-20', invalidated_at: '2026-11-27' },
  ]
  const nodes = wyckoffTimelineNodes(events, '2026-11-27')
  assert.equal(nodes.find(n => n.eventId === 'l1').parentEventId, 'sos1')
  assert.equal(nodes.find(n => n.eventId === 'l1').track, 'LPS')
  assert.equal(nodes.find(n => n.date === '2026-11-25').shape, 'cross')
  assert.equal(nodes.find(n => n.date === '2026-11-27').shape, 'rect')
})

test('timed-out classic and shallow LPS show one expiry marker instead of failure', () => {
  const day = '2026-03-04'
  const events = [
    { event_id: 'classic', parent_event_id: 'sos1', range_id: 'r1', event_type: 'LPS', state: 'LPS_FAILED', detected_at: '2026-02-06', invalidated_at: day },
    { event_id: 'shallow', parent_event_id: 'sos1', range_id: 'r1', event_type: 'LPS_SHALLOW', state: 'LPS_FAILED', detected_at: '2026-01-29', invalidated_at: day },
  ]
  const intervals = events.map(event => ({ event_id: event.event_id, parent_event_id: event.parent_event_id,
    range_id: event.range_id, event_type: event.event_type, kind: 'event', state: 'LPS_FAILED', cause: 'timeout',
    start_at: day, end_at: day }))
  const nodes = wyckoffTimelineNodes(events, day, intervals).filter(node => node.date === day)
  assert.equal(nodes.length, 2)
  assert.ok(nodes.every(node => node.shape === 'rect' && node.milestone === '观察超期'))
  const [series] = wyckoffTimelineSeries(nodes, [day], false, '#fff')
  assert.equal(series.data.length, 1)
  assert.equal(series.data[0].nodes.length, 2)
  assert.equal(series.data[0].symbol, 'rect')
})

test('dense same-track events aggregate without losing IDs or x alignment', () => {
  const nodes = wyckoffTimelineNodes(Array.from({ length: 6 }, (_, i) => ({ event_id: `s${i}`, event_type: 'SPRING_NEUTRAL', state: 'SPRING_DETECTED', detected_at: '2026-11-23' })), '2026-11-23')
  const [series] = wyckoffTimelineSeries(nodes, ['2026-11-23'], false, '#fff')
  assert.equal(series.data.length, 1)
  assert.equal(series.data[0].nodes.length, 6)
  assert.deepEqual(series.data[0].value, ['2026-11-23', 'Spring'])
  assert.equal(wyckoffTimelineSeries(nodes, ['2026-11-24'], false, '#fff')[0].data.length, 0)
})

test('classic and shallow LPS share one same-day icon while keeping both event IDs', () => {
  const events = [
    { event_id: 'classic', range_id: 'r1', event_type: 'LPS', state: 'LPS_CONFIRMED', detected_at: '2026-11-27', confirmed_at: '2026-11-27' },
    { event_id: 'shallow', range_id: 'r1', event_type: 'LPS_SHALLOW', state: 'LPS_SHALLOW_CANDIDATE', detected_at: '2026-11-27' },
  ]
  const nodes = wyckoffTimelineNodes(events, '2026-11-27')
  const [series] = wyckoffTimelineSeries(nodes, ['2026-11-27'], false, '#fff')
  assert.equal(series.data.length, 1)
  assert.equal(series.data[0].nodes.length, 3)
  assert.equal(series.data[0].node.milestone, '确认')
  assert.match(series.tooltip.formatter({ data: series.data[0] }), /classic[\s\S]*shallow/)
})

test('same-day SOS confirmation and LPS failures use separate rails with one LPS cross', () => {
  const events = [
    { event_id: 'sos1', range_id: 'r1', event_type: 'SOS', state: 'SOS_CONFIRMED', detected_at: '2026-11-26', confirmed_at: '2026-11-27' },
    { event_id: 'lps1', parent_event_id: 'sos1', range_id: 'r1', event_type: 'LPS', state: 'LPS_FAILED', detected_at: '2026-11-26', invalidated_at: '2026-11-27' },
    { event_id: 'lps2', parent_event_id: 'sos1', range_id: 'r1', event_type: 'LPS_SHALLOW', state: 'LPS_FAILED', detected_at: '2026-11-26', invalidated_at: '2026-11-27' },
  ]
  const intervals = [{ event_id: 'sos1', range_id: 'r1', event_type: 'SOS', kind: 'observation', track: 'SOS/LPS',
    state: 'LPS_OBSERVATION_ENDED', start_at: '2026-11-27', end_at: '2026-11-27' }]
  const nodes = wyckoffTimelineNodes(events, '2026-11-27', intervals)
  const [series] = wyckoffTimelineSeries(nodes, ['2026-11-27'], false, '#fff')
  assert.equal(series.data.length, 2)
  assert.equal(series.data.find(item => item.node.track === 'SOS').node.milestone, '确认')
  const lps = series.data.find(item => item.node.track === 'LPS')
  assert.equal(lps.node.milestone, '失效')
  assert.equal(lps.nodes.length, 3)
  assert.deepEqual(lps.node.groupedEventIds, ['lps1', 'lps2', 'sos1'])
  assert.equal(lps.symbolSize, 22)
  const tooltip = series.tooltip.formatter({ data: lps })
  assert.match(tooltip, /3 条关联事件/)
  for (const id of ['sos1', 'lps1', 'lps2']) assert.match(tooltip, new RegExp(id))
})

test('state bands follow recorded intervals, remain separate by event, and clip at the replay day', () => {
  const dates = ['2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27']
  const base = { range_id: 'r1', event_type: 'SPRING_NEUTRAL', kind: 'event', track: 'Spring', ongoing: false }
  const intervals = [
    { ...base, event_id: 's1', state: 'WAIT_TEST', start_at: '2026-11-23', end_at: '2026-11-25' },
    { ...base, event_id: 's2', state: 'WAIT_TEST', start_at: '2026-11-24', end_at: '2026-11-27' },
    { ...base, event_id: 's1', state: 'TEST_VALID', start_at: '2026-11-26', end_at: '2026-11-27' },
    { ...base, event_id: 's3', event_type: 'SOS', state: 'SOS_FAILED', cause: 'timeout', track: 'SOS/LPS', start_at: '2026-11-27', end_at: '2026-11-27' },
  ]
  const [series] = wyckoffTimelineBands(intervals, dates, '2026-11-26')
  assert.equal(series.data.length, 7)
  assert.equal(series.data.some(item => item.value[0] === '2026-11-27'), false)
  assert.notEqual(series.data.find(item => item.interval.event_id === 's1').value[2],
    series.data.find(item => item.interval.event_id === 's2').value[2])
  assert.equal(series.data.find(item => item.interval.state === 'TEST_VALID').itemStyle.color, '#22c55e')
  assert.equal(series.data.find(item => item.interval.state === 'TEST_VALID').value[4], 10)
  assert.equal(series.data.find(item => item.interval.event_id === 's2').value[4], 10)
  const band = series.renderItem({ coordSys: { x: 60, width: 100 } }, {
    value: index => series.data[0].value[index],
    coord: () => [85, 80],
    size: () => [50, 0],
  })
  assert.equal(band.shape.height, 10)
  assert.match(band.style.fill, /^#[0-9a-f]{6}$/)
  assert.equal(band.style.opacity, undefined)
  const [light] = wyckoffTimelineBands(intervals, dates, '2026-11-26', '#e4e4e7')
  const lightBand = light.renderItem({ coordSys: { x: 60, width: 100 } }, {
    value: index => light.data[0].value[index],
    coord: () => [85, 80],
    size: () => [50, 0],
  })
  assert.notEqual(lightBand.style.fill, band.style.fill)
  const [full] = wyckoffTimelineBands(intervals, dates, '2026-11-27')
  assert.equal(full.data.some(item => item.interval.event_id === 's3'), false)
  const expiry = wyckoffTimelineNodes([], '2026-11-27', [{ ...base, event_id: 's3', event_type: 'SOS', kind: 'observation', state: 'LPS_OBSERVATION_ENDED', start_at: '2026-11-27', end_at: '2026-11-27', track: 'SOS/LPS' }])
  assert.equal(expiry[0].shape, 'rect')
  assert.equal(expiry[0].track, 'LPS')
  assert.equal(expiry[0].date, '2026-11-27')
})

test('SOS structure and its LPS observation use different rails even with the same event ID', () => {
  const dates = ['2026-11-26', '2026-11-27']
  const base = { event_id: 'sos1', event_type: 'SOS', range_id: 'r1', track: 'SOS/LPS', ongoing: false }
  const intervals = [
    { ...base, kind: 'event', state: 'SOS_DETECTED', start_at: dates[0], end_at: dates[0] },
    { ...base, kind: 'observation', state: 'LPS_OBSERVATION', start_at: dates[1], end_at: dates[1] },
  ]
  const [series] = wyckoffTimelineBands(intervals, dates, dates[1])
  assert.deepEqual(series.data.map(item => item.value.slice(0, 2)), [[dates[0], 'SOS'], [dates[1], 'LPS']])
  assert.notEqual(series.data[0].itemStyle.color, series.data[1].itemStyle.color)
})

test('each SOS parent uses one LPS band even when its observation and LPS events overlap', () => {
  const dates = ['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04']
  const base = { range_id: 'r1', track: 'SOS/LPS', ongoing: false }
  const intervals = [
    { ...base, event_id: 'sos1', event_type: 'SOS', kind: 'observation', state: 'LPS_OBSERVATION', start_at: dates[0], end_at: dates[3] },
    { ...base, event_id: 'lps1', parent_event_id: 'sos1', event_type: 'LPS', kind: 'event', state: 'LPS_CANDIDATE', start_at: dates[1], end_at: dates[2] },
    { ...base, event_id: 'sos2', event_type: 'SOS', kind: 'observation', state: 'LPS_OBSERVATION', start_at: dates[1], end_at: dates[3] },
    { ...base, event_id: 'lps2', parent_event_id: 'sos2', event_type: 'LPS_SHALLOW', kind: 'event', state: 'LPS_SHALLOW_CANDIDATE', start_at: dates[2], end_at: dates[3] },
  ]
  const [series] = wyckoffTimelineBands(intervals, dates, dates[3])
  const overlap = series.data.filter(item => item.value[0] === dates[2] && item.value[1] === 'LPS')
  assert.equal(overlap.length, 2)
  assert.notEqual(overlap[0].value[2], overlap[1].value[2])
  assert.deepEqual(overlap.map(item => item.intervals.map(interval => interval.event_id)),
    [['sos1', 'lps1'], ['sos2', 'lps2']])
  const tooltip = series.tooltip.formatter({ data: overlap[0] })
  assert.match(tooltip, /sos1[\s\S]*lps1/)
  assert.doesNotMatch(tooltip, /sos2|lps2/)
})

test('Spring observation and later confirmation appear on their actual dates', () => {
  const markers = wyckoffEventMarkers({
    event_type: 'SPRING_NEUTRAL', state: 'SPRING_CONFIRMED',
    detected_at: '2026-11-23', test_candidate_at: '2026-11-25', confirmed_at: '2026-11-27',
  })
  assert.deepEqual(markers.map(({ date, kind }) => [date, kind]), [
    ['2026-11-23', 'neutral'], ['2026-11-25', 'neutral'], ['2026-11-27', 'buy'],
  ])
  assert.match(markers[0].label, /常量Spring 检测/)
  assert.match(markers[1].label, /回测候选/)
})

test('supply Test and demand confirmation are separate milestones', () => {
  const markers = wyckoffEventMarkers({
    event_type: 'SPRING_LOW_SUPPLY', state: 'SPRING_CONFIRMED',
    detected_at: '2026-11-23', tested_at: '2026-11-25', confirmed_at: '2026-11-27',
  })
  assert.equal(markers.find(marker => marker.label.endsWith('回测有效')).date, '2026-11-25')
  assert.equal(markers.find(marker => marker.label.endsWith(' 确认')).date, '2026-11-27')
})

test('older Test caches remain readable without fabricating demand confirmation', () => {
  const markers = wyckoffEventMarkers({
    event_type: 'SPRING_NEUTRAL', state: 'TEST_VALID',
    detected_at: '2026-11-23', confirmed_at: '2026-11-25',
  })
  assert.deepEqual(markers.map(marker => marker.date), ['2026-11-23', '2026-11-25'])
  assert.match(markers[1].label, /回测有效/)
})

test('LPS candidates are observations and LPS confirmation uses confirmed_at', () => {
  const markers = wyckoffEventMarkers({
    event_type: 'LPS', state: 'LPS_CONFIRMED',
    detected_at: '2026-11-23', confirmed_at: '2026-11-25',
  })
  assert.equal(markers[0].kind, 'neutral')
  assert.equal(markers[1].kind, 'buy')
  assert.equal(markers[1].date, '2026-11-25')
})

test('SOS confirmation is a structure marker rather than a buy marker', () => {
  const markers = wyckoffEventMarkers({
    event_type: 'SOS', state: 'SOS_CONFIRMED',
    detected_at: '2026-11-23', confirmed_at: '2026-11-24',
  })
  assert.deepEqual(markers.map(({ date, kind }) => [date, kind]), [
    ['2026-11-23', 'neutral'], ['2026-11-24', 'neutral'],
  ])
  assert.match(markers[1].label, /SOS 确认/)
})

test('failed and direct-confirmed events retain their own dates', () => {
  const failed = wyckoffEventMarkers({
    event_type: 'LPS_SHALLOW', state: 'LPS_FAILED',
    detected_at: '2026-11-23', invalidated_at: '2026-11-25',
  })
  assert.equal(failed[1].date, '2026-11-25')
  assert.equal(failed[1].kind, 'neutral')
  const direct = wyckoffEventMarkers({
    event_type: 'SPRING_LOW_SUPPLY', state: 'SPRING_CONFIRMED',
    detected_at: '2026-11-23', confirmed_at: '2026-11-24', research: { confirmation_path: 'direct' },
  })
  assert.match(direct[1].label, /直接转强确认/)
  assert.equal(direct[1].date, '2026-11-24')
})
