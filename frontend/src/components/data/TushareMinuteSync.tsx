import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Download, Loader2, RefreshCw } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'

export function TushareMinuteSync({ busy = false, onJobStart }: {
  busy?: boolean
  onJobStart?: (jobId: string) => void
}) {
  const qc = useQueryClient()
  const matrix = useQuery({ queryKey: QK.capabilityMatrix, queryFn: api.capabilityMatrix })
  const status = useQuery({ queryKey: QK.dataStatus, queryFn: api.dataStatus })
  const available = matrix.data?.capabilities.find(c => c.id === 'minute')
    ?.candidates.some(c => c.name === 'tushare_proxy' && c.available) ?? false
  const latest = status.data?.daily?.latest_date?.slice(0, 10) ?? ''
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [forceDate, setForceDate] = useState('')
  const from = start || latest
  const to = end || latest
  const rerunDate = forceDate || latest
  const mutation = useMutation({
    mutationFn: ({ from, to, force = false }: { from: string; to: string; force?: boolean }) =>
      api.syncTushareMinute(from, to, force ? [from] : []),
    onSuccess: ({ job_id }) => {
      qc.invalidateQueries({ queryKey: QK.pipelineJobs })
      onJobStart?.(job_id)
    },
  })
  const disabled = busy || mutation.isPending || !available
  const inputClass = 'min-w-0 w-full h-8 px-2 rounded-btn border border-border bg-base text-xs text-foreground [color-scheme:light] dark:[color-scheme:dark]'

  return (
    <div className="pt-3 border-t border-border space-y-3">
      <div>
        <div className="text-xs font-medium text-foreground">Tushare 中转 · 历史分钟线</div>
        <p className="mt-1 text-[11px] text-muted leading-relaxed">
          独立拉取入口。按本地日 K 的交易日期和股票补齐，以 Tushare 同日日 K 校验；已完整的日期跳过，每批写盘，停止后可继续。
        </p>
        <p className="mt-1 text-[11px] text-muted leading-relaxed">
          默认 4 路并发，同股连续缺口合并为最多 20 个自然日的请求；遇限流自动降速退避，完整性校验保持不变。
        </p>
      </div>
      {!available && (
        <p className="text-[11px] text-warning" role="status">
          {matrix.isLoading ? '正在检查 Tushare 中转…' : 'Tushare 中转不可用，请到数据源设置检查配置。'}
        </p>
      )}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
        <label className="min-w-0 space-y-1 text-[11px] text-secondary">
          <span>开始日期</span>
          <input aria-label="Tushare 分钟开始日期" type="date" value={from} max={to || undefined}
            onChange={e => setStart(e.target.value)} disabled={disabled} className={inputClass} />
        </label>
        <label className="min-w-0 space-y-1 text-[11px] text-secondary">
          <span>结束日期</span>
          <input aria-label="Tushare 分钟结束日期" type="date" value={to} min={from || undefined} max={latest || undefined}
            onChange={e => setEnd(e.target.value)} disabled={disabled} className={inputClass} />
        </label>
      </div>
      <button type="button" disabled={disabled || !from || !to || from > to}
        onClick={() => mutation.mutate({ from, to })}
        className="w-full inline-flex items-center justify-center gap-1.5 rounded-btn border border-accent/40 bg-accent/10 px-3 py-2 text-xs font-medium text-accent disabled:opacity-40">
        {mutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
        补齐所选范围（跳过完整日期）
      </button>
      <div className="space-y-2 rounded-btn border border-border p-2.5">
        <label className="block space-y-1 text-[11px] text-secondary">
          <span>重新拉取指定日期</span>
          <input aria-label="Tushare 分钟重拉日期" type="date" value={rerunDate} max={latest || undefined}
            onChange={e => setForceDate(e.target.value)} disabled={disabled} className={inputClass} />
        </label>
        <p className="text-[10px] text-muted leading-relaxed">
          当天全部有成交的 A 股重新拉取。通过完整性校验后覆盖对应股票，失败时保留原数据。
        </p>
        <button type="button" disabled={disabled || !rerunDate}
          onClick={() => mutation.mutate({ from: rerunDate, to: rerunDate, force: true })}
          className="w-full inline-flex items-center justify-center gap-1.5 rounded-btn border border-warning/40 px-3 py-1.5 text-xs text-warning disabled:opacity-40">
          <RefreshCw className="h-3 w-3" />重拉此日期并覆盖
        </button>
      </div>
      <p className="text-[10px] text-muted leading-relaxed">
        仅已收盘的 A 股交易日。需先有对应日 K 和 Enriched（用于股票范围及复权衔接）；每股须覆盖 240 个连续竞价分钟，并与 Tushare 同日日 K 核对。两源数值差异不拦截，不会自动覆盖本地日 K。
      </p>
      {busy && <p className="text-[11px] text-muted">已有数据任务运行，请等待完成。</p>}
      {mutation.isError && <p role="alert" className="text-[11px] text-danger">{mutation.error.message}</p>}
    </div>
  )
}
