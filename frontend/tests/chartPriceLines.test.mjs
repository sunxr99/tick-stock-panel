import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import * as echarts from 'echarts'
import ts from 'typescript'

const source = readFileSync(new URL('../src/lib/chartPriceLines.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
})
const { boundedPriceLineSeries } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
const dates = Array.from({ length: 10 }, (_, i) => `2026-11-${String(i + 1).padStart(2, '0')}`)
const boundary = { start: dates[0], end: dates[7], value: 4, label: 'SOS frozen Creek', color: '#38bdf8' }

function render(series, start, end) {
  const chart = echarts.init(null, null, { renderer: 'svg', ssr: true, width: 800, height: 400 })
  try {
    chart.setOption({
      animation: false, xAxis: { type: 'category', data: dates }, yAxis: { min: 2, max: 6 },
      dataZoom: [{ type: 'inside', startValue: dates[start], endValue: dates[end] }],
      series: [{ type: 'line', data: dates.map(() => 3), showSymbol: false }, ...series],
    })
    return chart.renderToSVGString()
  } finally {
    chart.dispose()
  }
}

const hasBoundary = svg => /<path\b[^>]*\bd="[^"]+"[^>]*stroke="#38bdf8"/.test(svg)

test('a frozen range remains visible when its start or both endpoints are outside the zoom window', () => {
  // Reproduce why the old endpoint-only markLine disappeared on node selection.
  const legacy = [{ type: 'line', data: dates.map(() => null), markLine: {
    symbol: 'none', lineStyle: { color: boundary.color },
    data: [[{ xAxis: boundary.start, yAxis: boundary.value }, { xAxis: boundary.end, yAxis: boundary.value }]],
  } }]
  assert.equal(hasBoundary(render(legacy, 3, 9)), false)
  const series = boundedPriceLineSeries([boundary], dates, '#fff', '#18181b')
  for (const [start, end] of [[0, 9], [3, 9], [3, 6], [0, 5]]) {
    assert.equal(hasBoundary(render(series, start, end)), true, `zoom ${start}..${end}`)
  }
  assert.equal(hasBoundary(render(series, 8, 9)), false)
})

test('bounded lines stop at the selected date and never extend across gaps or invalid ranges', () => {
  const [series] = boundedPriceLineSeries([{ ...boundary, start: '2026-10-30', end: dates[5] }], dates, '#fff', '#18181b')
  assert.deepEqual(series.data, [4, 4, 4, 4, 4, 4, null, null, null, null])
  assert.equal(series.endLabel.formatter, boundary.label)
  assert.deepEqual(boundedPriceLineSeries([
    { ...boundary, end: '2026-10-30' },
    { ...boundary, value: NaN },
    { ...boundary, start: dates[8], end: dates[3] },
    { value: 4 },
  ], dates, '#fff', '#18181b'), [])
})
