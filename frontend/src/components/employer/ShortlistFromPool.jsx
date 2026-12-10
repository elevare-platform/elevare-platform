import { useCallback, useEffect, useRef, useState } from 'react'
import { Loader2, Users } from 'lucide-react'
import { Button } from '@/components/ui/button'
import PlanUpgradeLink from '@/components/PlanUpgradeLink'
import api from '@/lib/api'

const POLL_MS = 3000
const ACTIVE = ['queued', 'running']

function plural(n, word) {
  return `${n} ${word}${n === 1 ? '' : 's'}`
}

// "Shortlist from pool" on a job: the backend ranks the CVs already in the pool, scores the
// closest 50 and adds those at the cut-off or above to the job. It runs in the background, so
// this shows its progress and, when it ends, exactly what happened (never a bare "done").
// The parent mounts it with key={jobId}, so another job starts from a clean state.
export default function ShortlistFromPool({ jobId, onFinished }) {
  const [run, setRun] = useState(null)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState(null)
  const wasActive = useRef(false)

  const load = useCallback(
    () => api.get(`/api/v1/talent-pool/jobs/${jobId}/shortlist`)
      .then(({ data }) => setRun(data?.run ?? null))
      // Leave what is shown; the next poll tries again.
      .catch(() => {}),
    [jobId]
  )

  useEffect(() => {
    let cancelled = false
    api.get(`/api/v1/talent-pool/jobs/${jobId}/shortlist`)
      .then(({ data }) => { if (!cancelled) setRun(data?.run ?? null) })
      .catch(() => {})
    return () => { cancelled = true }
  }, [jobId])

  const running = Boolean(run && ACTIVE.includes(run.status) && !run.stalled)

  useEffect(() => {
    if (!running) return undefined
    const timer = setInterval(load, POLL_MS)
    return () => clearInterval(timer)
  }, [running, load])

  // When a run ends, the list behind it has new candidates in it.
  useEffect(() => {
    if (running) wasActive.current = true
    else if (wasActive.current) {
      wasActive.current = false
      onFinished?.()
    }
  }, [running, onFinished])

  const start = async () => {
    setStarting(true)
    setError(null)
    try {
      const { data } = await api.post(`/api/v1/talent-pool/jobs/${jobId}/shortlist`)
      setRun(data)
    } catch (err) {
      const body = err.response?.data
      setError({
        message: body?.message ?? 'The shortlist could not be started. Please try again.',
        upgrade: body?.code === 'PLAN_UPGRADE_REQUIRED',
      })
      if (body?.code === 'SHORTLIST_RUNNING') load()
    } finally {
      setStarting(false)
    }
  }

  const label = run && !running && run.status !== 'failed' && !run.stalled
    ? `Score the next ${run.requested}`
    : 'Shortlist from pool'

  return (
    <div className="rounded-xl border border-border bg-white p-4 space-y-2" data-testid="shortlist-from-pool">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="text-sm text-text-muted">
          <span className="font-medium text-text">Shortlist from pool.</span>{' '}
          Finds the CVs in the pool closest to this job, scores the best 50 and adds those scoring
          65 or more to this job.
        </div>
        <Button size="sm" variant="outline" onClick={start} disabled={starting || running}
          className="flex items-center gap-1.5 flex-shrink-0">
          {starting || running ? <Loader2 size={13} className="animate-spin" /> : <Users size={13} />}
          {running ? 'Shortlisting…' : label}
        </Button>
      </div>

      {error && (
        <p className="text-sm text-red-600" role="alert">
          {error.message}
          {error.upgrade && <PlanUpgradeLink />}
        </p>
      )}

      {run && <RunStatus run={run} running={running} />}
    </div>
  )
}

function RunStatus({ run, running }) {
  if (running) {
    if (run.status === 'queued' || run.total === 0) {
      return <p className="text-sm text-text-muted">Finding the closest CVs in the pool…</p>
    }
    const pct = Math.round((run.done / run.total) * 100)
    return (
      <div className="space-y-1">
        <div className="h-1.5 rounded-full bg-surface-muted overflow-hidden">
          <div className="h-full bg-brand-blue transition-all" style={{ width: `${pct}%` }} />
        </div>
        <p className="text-sm text-text-muted">
          {run.done} of {run.total} looked at · {run.added} added so far
        </p>
      </div>
    )
  }
  if (run.stalled) {
    return (
      <p className="text-sm text-amber-700">
        The last shortlist stopped before it finished ({run.done} of {run.total} looked at,{' '}
        {run.added} added). Start it again to carry on with the rest.
      </p>
    )
  }
  if (run.status === 'failed') {
    return <p className="text-sm text-red-600">{run.error ?? 'The last shortlist could not run.'}</p>
  }
  if (run.total === 0) {
    return (
      <p className="text-sm text-text-muted">
        No more CVs in the pool are close enough to this job.
      </p>
    )
  }
  const parts = [
    `${plural(run.added, 'candidate')} added (scored ${run.cutoff} or more)`,
    `${run.below_cutoff} below ${run.cutoff}, not added`,
  ]
  if (run.skipped) parts.push(`${run.skipped} skipped (already applied, already on this job, or not usable)`)
  if (run.could_not_score) parts.push(`${run.could_not_score} could not be scored`)
  return (
    <div className="space-y-1">
      <p className="text-sm text-text">
        Last shortlist: {plural(run.total, 'CV')} looked at. {parts.join(', ')}.
      </p>
      {run.error && <p className="text-sm text-amber-700">{run.error}</p>}
      {run.could_not_score > 0 && !run.error && (
        <p className="text-sm text-text-muted">
          Those that could not be scored are tried again by the next shortlist.
        </p>
      )}
    </div>
  )
}
