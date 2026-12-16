import { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  Upload, X, FileText, RefreshCw, ChevronDown, UserPlus,
  Briefcase, Zap, Users, TrendingUp, Search, Filter,
  CheckCircle2, Clock, Archive, Star, ChevronRight,
  BarChart3, Brain, AlertCircle, ExternalLink,
} from 'lucide-react'
import Navbar from '@/components/layout/Navbar'
import Footer from '@/components/layout/Footer'
import { useToast } from '@/components/admin/Toast'
import { useAuth } from '@/context/AuthContext'
import { useReportStep } from '@/hooks/useOnboarding'
import PlanUpgradeLink from '@/components/PlanUpgradeLink'
import { isPlanLimitMessage } from '@/lib/planErrors'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import api from '@/lib/api'
import CandidateProfilePanel from '@/components/candidates/CandidateProfilePanel'
import SourcedCvModal from '@/components/employer/SourcedCvModal'
import NewBadge from '@/components/employer/NewBadge'
import SamePersonBadge from '@/components/employer/SamePersonBadge'
import ShortlistFromPool from '@/components/employer/ShortlistFromPool'
import CandidateActionModal from '@/components/employer/CandidateActionModal'
import { AgeLabel, MinScoreNote, TalentPoolFilterControls } from '@/components/employer/TalentPoolFilters'
import { useTalentPoolFilters } from '@/hooks/useTalentPoolFilters'
import { matchScoreBand, scoreFailureHelp } from '@/lib/matchScore'
import { groupJobsByStatus } from '@/lib/jobGroups'

// ─── Constants ───────────────────────────────────────────────────────────────

const SOURCES = ['email', 'gmail_import', 'zoho_import', 'referral', 'linkedin', 'other']
const STATUSES = ['new', 'shortlisted', 'promoted_pending', 'promoted', 'archived']

const STATUS_CONFIG = {
  new:              { label: 'New',             icon: Clock,         color: 'bg-blue-100 text-blue-700 border-blue-200' },
  shortlisted:      { label: 'Shortlisted',     icon: Star,          color: 'bg-green-100 text-green-700 border-green-200' },
  promoted_pending: { label: 'Invite Sent',     icon: Clock,         color: 'bg-amber-100 text-amber-700 border-amber-200' },
  promoted:         { label: 'Promoted',        icon: CheckCircle2,  color: 'bg-emerald-100 text-emerald-700 border-emerald-200' },
  archived:         { label: 'Archived',        icon: Archive,       color: 'bg-gray-100 text-gray-500 border-gray-200' },
}

// Without a job the list is the whole pool: a CV's status there is only "removed from the pool"
// or the promotion steps (its new / shortlisted / archived status is per job).
const POOL_STATUS_FILTERS = [
  { value: 'archived', label: 'Removed from pool' },
  { value: 'promoted_pending', label: 'Invite Sent' },
  { value: 'promoted', label: 'Promoted' },
]

function RemovedBadge() {
  return (
    <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium border bg-gray-100 text-gray-500 border-gray-200">
      <Archive size={10} />
      Removed from pool
    </span>
  )
}

// "Remove from pool" / "Return to pool": only for the company that added the CV, or an admin.
function PoolMembershipButton({ profile, isAdmin, onInPoolChange }) {
  const removed = profile.removed_from_pool ?? profile.status === 'archived'
  const mayChange = (isAdmin || profile.ownership === 'own_sourced') &&
    !['promoted', 'promoted_pending'].includes(profile.status)
  if (!mayChange || !onInPoolChange) return null
  return (
    <button
      onClick={() => onInPoolChange(profile.id, removed)}
      className="flex-shrink-0 text-xs font-medium text-text-muted hover:text-brand-blue flex items-center gap-1"
    >
      <Archive size={11} /> {removed ? 'Return to pool' : 'Remove from pool'}
    </button>
  )
}

const SOURCE_ICONS = {
  email: '📧', gmail_import: '📨', zoho_import: '📩', referral: '🤝', linkedin: '💼', other: '📎',
}

// The note typed when the CV was added. A mailbox import writes the sender's email there instead,
// and an email is never shown in the list.
const noteToShow = (profile) => (profile.source_note?.includes('@') ? null : profile.source_note)

const SOURCE_LABELS = {
  email: 'Email', gmail_import: 'Gmail', zoho_import: 'Zoho', referral: 'Referral', linkedin: 'LinkedIn', other: 'Other',
}

function ScoreBadge({ score, failure }) {
  const band = matchScoreBand(score, failure)
  return (
    <div
      title={score != null ? `Raw score: ${score}/100` : (scoreFailureHelp(failure) ?? undefined)}
      className={cn(
        'px-2.5 py-1.5 rounded-full border text-xs font-bold flex-shrink-0 whitespace-nowrap',
        band.className
      )}
    >
      {band.label}
    </div>
  )
}

function StatusBadge({ status }) {
  const cfg = STATUS_CONFIG[status]
  if (!cfg) return null
  const Icon = cfg.icon
  return (
    <span className={cn('inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium border', cfg.color)}>
      <Icon size={10} />
      {cfg.label}
    </span>
  )
}

// ─── Upload Drawer ────────────────────────────────────────────────────────────

// The options of a job picker, grouped (Active, Drafts) so a long list can be
// scanned; closed jobs appear only when one is already chosen.
function JobOptions({ jobs, selectedId }) {
  return groupJobsByStatus(jobs, selectedId).map((group) => (
    <optgroup key={group.label} label={group.label}>
      {group.jobs.map((j) => <option key={j.id} value={j.id}>{j.title}</option>)}
    </optgroup>
  ))
}

function UploadDrawer({ open, onClose, onUploaded, jobs, defaultJobId }) {
  const dropRef = useRef(null)
  const [files, setFiles] = useState([])
  const [source, setSource] = useState('other')
  const [sourceNote, setSourceNote] = useState('')
  // null until the user picks one; until then the page's own job (the one in the
  // address or chosen above the list) is the default.
  const [chosenJobId, setChosenJobId] = useState(null)
  const jobId = chosenJobId ?? defaultJobId ?? ''
  const [dragging, setDragging] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [results, setResults] = useState([])
  const [progress, setProgress] = useState(null) // { done, total } for polling
  const [error, setError] = useState(null)

  const reset = () => {
    setFiles([]); setSourceNote(''); setChosenJobId(null)
    setError(null); setResults([]); setProgress(null)
  }

  const addFiles = (newFiles) => {
    const pdfs = newFiles.filter(f => f.type === 'application/pdf')
    setFiles(prev => [...prev, ...pdfs].slice(0, 20))
  }

  const handleDrop = (e) => {
    e.preventDefault(); setDragging(false)
    addFiles(Array.from(e.dataTransfer.files))
  }

  // Poll submission statuses until all reach a terminal state
  const pollUntilDone = useCallback(async (submissionIds) => {
    const TERMINAL = ['completed', 'failed', 'flagged']
    const total = submissionIds.length
    const pending = new Set(submissionIds)

    setProgress({ done: 0, total })

    while (pending.size > 0) {
      await new Promise(r => setTimeout(r, 2500))
      for (const sid of [...pending]) {
        try {
          const { data } = await api.get(`/api/v1/ai/cv-parsing/${sid}`)
          if (TERMINAL.includes(data.parse_status)) {
            pending.delete(sid)
            setProgress(p => ({ ...p, done: total - pending.size }))
          }
        } catch { pending.delete(sid) }
      }
    }
    setProgress(p => ({ ...p, done: total }))
    onUploaded()
  }, [onUploaded])

  const handleSubmit = async () => {
    if (!files.length) return
    setUploading(true); setError(null); setResults([])
    try {
      const form = new FormData()
      files.forEach(f => form.append('files', f))
      form.append('source', source)
      if (sourceNote) form.append('source_note', sourceNote)
      if (jobId) form.append('sourced_for_job_id', jobId)
      const { data } = await api.post('/api/v1/talent-pool/submit-batch', form)
      const batchResults = data.results ?? []
      setResults(batchResults)
      setFiles([])

      // Start polling for queued submissions
      const submissionIds = batchResults
        .filter(r => r.status === 'queued' && r.submission_id)
        .map(r => r.submission_id)
      if (submissionIds.length > 0) {
        pollUntilDone(submissionIds)
      } else {
        onUploaded()
      }
    } catch (err) {
      const status = err.response?.status
      const detail = err.response?.data?.detail
      const message = err.response?.data?.message
      if (status === 403 && typeof message === 'string') {
        // The plan's own message, for example "Your plan includes 10 CV uploads a month..."
        setError(message)
      } else if (status === 413) {
        setError('Files are too large. Each CV should be under 10 MB. Try compressing or splitting the batch.')
      } else if (status === 415 || (typeof detail === 'string' && detail.toLowerCase().includes('pdf'))) {
        setError('Only PDF files are accepted. Please check your files and try again.')
      } else if (status === 429) {
        setError('Too many uploads. Please wait a moment and try again.')
      } else if (status === 422) {
        setError('Invalid request. Please check your files and form fields.')
      } else if (status >= 500) {
        setError('Server error. Our team has been notified. Please try again shortly.')
      } else {
        setError(detail ?? 'Upload failed. Please try again.')
      }
    } finally {
      setUploading(false)
    }
  }

  if (!open) return null

  return (
    <div className="fixed inset-0 z-50 flex" onClick={onClose}>
      <div className="absolute inset-0 bg-black/40 backdrop-blur-sm" aria-hidden="true" />
      <div
        className="relative ml-auto w-full max-w-md bg-white h-full overflow-y-auto shadow-2xl flex flex-col"
        onClick={e => e.stopPropagation()}
        role="dialog" aria-modal="true" aria-label="Add to Talent Pool"
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-5 border-b border-border">
          <div>
            <h2 className="font-semibold text-text text-base">Add to Talent Pool</h2>
            <p className="text-xs text-text-muted mt-0.5">Upload up to 20 CVs (batch processed)</p>
          </div>
          <button onClick={onClose} className="p-1.5 rounded-lg text-text-muted hover:text-text hover:bg-surface-muted transition-colors">
            <X size={18} />
          </button>
        </div>

        <div className="flex-1 px-6 py-6 space-y-5">
          {/* Drop zone */}
          <div
            ref={dropRef}
            onDragOver={e => { e.preventDefault(); setDragging(true) }}
            onDragLeave={() => setDragging(false)}
            onDrop={handleDrop}
            onClick={() => document.getElementById('tp-drawer-file').click()}
            className={cn(
              'rounded-xl border-2 border-dashed p-8 text-center cursor-pointer transition-all duration-200',
              dragging ? 'border-brand-blue bg-brand-blue/5 scale-[1.01]' : 'border-border hover:border-brand-blue/50 hover:bg-surface-muted'
            )}
          >
            <div className="w-12 h-12 rounded-xl bg-brand-blue/10 flex items-center justify-center mx-auto mb-3">
              <Upload size={20} className="text-brand-blue" />
            </div>
            <p className="text-sm font-medium text-text mb-1">Drop PDFs here</p>
            <p className="text-xs text-text-muted">
              {files.length > 0 ? `${files.length} file${files.length > 1 ? 's' : ''} selected` : <>or <span className="text-brand-blue font-medium">browse files</span> · up to 20</>}
            </p>
            <input id="tp-drawer-file" type="file" accept="application/pdf" multiple className="sr-only"
              onChange={e => addFiles(Array.from(e.target.files))} />
          </div>

          {/* File list */}
          {files.length > 0 && (
            <div className="space-y-1.5 max-h-40 overflow-y-auto">
              {files.map((f, i) => (
                <div key={i} className="flex items-center gap-2 px-3 py-2 rounded-lg border border-border bg-white text-sm">
                  <FileText size={13} className="text-brand-blue flex-shrink-0" />
                  <span className="flex-1 truncate text-text text-xs">{f.name}</span>
                  <span className="text-xs text-text-muted">{(f.size / 1024).toFixed(0)} KB</span>
                  <button type="button" onClick={e => { e.stopPropagation(); setFiles(prev => prev.filter((_, j) => j !== i)) }}
                    className="text-text-muted hover:text-red-500 transition-colors">
                    <X size={12} />
                  </button>
                </div>
              ))}
            </div>
          )}

          {/* Batch results */}
          {results.length > 0 && (
            <div className="space-y-1.5">
              <p className="text-xs font-semibold text-text-muted uppercase tracking-wide">Results</p>
              {results.map((r, i) => {
                // queued: added; attached: it was already in the pool without a job and is
                // now on this one; duplicate: already in the pool, nothing was added;
                // already_applied / registered: the person is already here (r.error says how).
                const added = r.status === 'queued' || r.status === 'attached'
                const alreadyHere = ['duplicate', 'already_applied', 'registered'].includes(r.status)
                return (
                  <div key={i} className={cn(
                    'flex items-center gap-2 px-3 py-2 rounded-lg border text-xs',
                    added
                      ? 'border-green-200 bg-green-50 text-green-700'
                      : alreadyHere
                      ? 'border-amber-200 bg-amber-50 text-amber-700'
                      : 'border-red-200 bg-red-50 text-red-700'
                  )}>
                    {added ? <CheckCircle2 size={12} /> : <AlertCircle size={12} />}
                    <span className="flex-1 truncate">{r.filename}</span>
                    <span>
                      {r.status === 'queued'
                        ? 'Queued'
                        : r.status === 'attached'
                        ? 'Already in pool, added to this job'
                        : r.status === 'duplicate'
                        ? (r.linked_job_id ? 'Already in pool, for a job' : 'Already in pool')
                        : r.error}
                      {/* This month's upload allowance is spent: say how to get more. */}
                      {r.status === 'limit_reached' && <PlanUpgradeLink />}
                    </span>
                  </div>
                )
              })}
            </div>
          )}

          {/* Parsing progress bar */}
          {progress && (
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs text-text-muted">
                <span>
                  {progress.done < progress.total
                    ? `Parsing & scoring… ${progress.done} / ${progress.total}`
                    : `All ${progress.total} CV${progress.total > 1 ? 's' : ''} processed`}
                </span>
                <span>{Math.round((progress.done / progress.total) * 100)}%</span>
              </div>
              <div className="w-full h-1.5 rounded-full bg-surface-muted overflow-hidden">
                <div
                  className="h-full rounded-full bg-brand-blue transition-all duration-500"
                  style={{ width: `${(progress.done / progress.total) * 100}%` }}
                />
              </div>
            </div>
          )}

          {/* Source */}
          <div>
            <label className="text-xs font-medium text-text-muted uppercase tracking-wide mb-2 block">Source</label>
            <div className="grid grid-cols-2 gap-2">
              {SOURCES.map(s => (
                <button key={s} type="button" onClick={() => setSource(s)}
                  className={cn(
                    'flex items-center gap-2 px-3 py-2.5 rounded-lg border text-sm font-medium transition-all',
                    source === s
                      ? 'border-brand-blue bg-brand-blue/5 text-brand-blue'
                      : 'border-border text-text-muted hover:border-brand-blue/40 hover:text-text'
                  )}>
                  <span>{SOURCE_ICONS[s]}</span>
                  <span className="capitalize">{s}</span>
                </button>
              ))}
            </div>
          </div>

          {/* Job attachment */}
          <div>
            <label className="text-xs font-medium text-text-muted uppercase tracking-wide mb-2 block">
              Attach to Job <span className="normal-case font-normal">(optional: enables immediate scoring)</span>
            </label>
            <div className="relative">
              <select value={jobId} onChange={e => setChosenJobId(e.target.value)}
                className="w-full text-sm rounded-lg border border-border px-3 py-2.5 pr-8 appearance-none focus:outline-none focus:ring-2 focus:ring-brand-blue bg-white">
                <option value="">No job (add to pipeline only)</option>
                <JobOptions jobs={jobs} selectedId={jobId} />
              </select>
              <ChevronDown size={14} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-text-muted" />
            </div>
            {jobId && (
              <p className="text-xs text-green-600 mt-1.5 flex items-center gap-1">
                <Zap size={11} /> Scoring will run automatically after parsing
              </p>
            )}
          </div>

          {/* Note */}
          <div>
            <label className="text-xs font-medium text-text-muted uppercase tracking-wide mb-2 block">Source note (optional)</label>
            <input value={sourceNote} onChange={e => setSourceNote(e.target.value)}
              placeholder="e.g. Referred by John Doe via LinkedIn"
              className="w-full text-sm rounded-lg border border-border px-3 py-2.5 focus:outline-none focus:ring-2 focus:ring-brand-blue" />
          </div>

          {error && (
            <div className="flex items-start gap-2 rounded-lg bg-red-50 border border-red-200 px-3 py-2.5 text-sm text-red-700">
              <AlertCircle size={14} className="flex-shrink-0 mt-0.5" />
              <span>
                {error}
                {isPlanLimitMessage(error) && <PlanUpgradeLink />}
              </span>
            </div>
          )}
        </div>

        <div className="px-6 py-5 border-t border-border space-y-2">
          <Button onClick={handleSubmit} disabled={!files.length || uploading} className="w-full" size="lg">
            {uploading
              ? `Uploading ${files.length} CV${files.length > 1 ? 's' : ''}…`
              : files.length > 0
                ? `Add ${files.length} CV${files.length > 1 ? 's' : ''} to Talent Pool`
                : 'Add to Talent Pool'}
          </Button>
          {results.length > 0 && (
            <div className="flex flex-col gap-1.5">
              <button
                onClick={() => { onUploaded(); onClose() }}
                className="w-full text-xs font-medium text-brand-blue hover:text-brand-blue-dark transition-colors py-1.5 rounded-lg border border-brand-blue/20 hover:bg-brand-blue/5"
              >
                Run in background
              </button>
              <button onClick={() => { reset(); onClose() }} className="w-full text-xs text-text-muted hover:text-text transition-colors py-1">
                Close drawer
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

// ─── CV Access Button ─────────────────────────────────────────────────────────
// Ownership-aware: self-registered candidates open their real profile,
// own-sourced or already-entitled admin-sourced candidates open the CV
// directly, and admin-sourced candidates without an accepted introduction
// go to Request Introduction instead of a dead-end "CV not available".

function CvAccessButton({ profile, onOpen }) {
  const [showPanel, setShowPanel] = useState(false)
  const [showCvModal, setShowCvModal] = useState(false)
  const [showActionModal, setShowActionModal] = useState(false)

  const isSelfRegistered = profile.ownership === 'self_registered' && profile.candidate_profile_id
  const canViewCv = profile.has_cv_access

  const handleClick = (e) => {
    e.stopPropagation()
    // Opening the profile or the CV is what makes it "seen". Asking for an introduction is not.
    if (isSelfRegistered) {
      onOpen?.(profile.id, profile.is_new)
      return setShowPanel(true)
    }
    if (canViewCv) {
      onOpen?.(profile.id, profile.is_new)
      return setShowCvModal(true)
    }
    setShowActionModal(true)
  }

  const label = isSelfRegistered ? 'Profile' : canViewCv ? 'CV' : 'Request'

  return (
    <>
      <button
        onClick={handleClick}
        title={isSelfRegistered ? 'View Profile' : canViewCv ? 'View CV' : 'Request Introduction'}
        className="flex items-center gap-1 text-xs font-medium text-text-muted hover:text-brand-blue transition-colors"
      >
        <ExternalLink size={12} />
        <span>{label}</span>
      </button>

      {showPanel && (
        <CandidateProfilePanel profileId={profile.candidate_profile_id} onClose={() => setShowPanel(false)} />
      )}
      {showCvModal && (
        <SourcedCvModal profileId={profile.id} onClose={() => setShowCvModal(false)} />
      )}
      {showActionModal && (
        <CandidateActionModal
          match={{
            id: profile.id,
            ownership: profile.ownership,
            candidate_name: profile.candidate_name,
            current_title: profile.candidate_current_title,
          }}
          onClose={() => setShowActionModal(false)}
        />
      )}
    </>
  )
}

// ─── Candidate Card (job-scoped ranked view) ──────────────────────────────────

function CandidateCard({ profile, rank, isAdmin, onPromote, onStatusChange, onSeen }) {
  const [expanded, setExpanded] = useState(false)
  // Opening the reasoning counts as having looked at the candidate.
  const toggleDetails = () => {
    if (!expanded) onSeen?.(profile.id, profile.is_new)
    setExpanded((v) => !v)
  }

  const hasReasoning = profile.ai_fit_summary || profile.ai_strengths?.length > 0
  const hasDetails = hasReasoning || profile.summary || profile.skills?.length > 0

  return (
    <div className={cn(
      'group rounded-xl border bg-white overflow-hidden transition-all duration-200',
      'hover:shadow-md hover:border-brand-blue/20',
      expanded ? 'shadow-md border-brand-blue/20' : 'border-border'
    )}>
      {/* Phone: the rank and name share the first line, and the score, status and buttons drop
          to a second line (the wrapper below). From `sm` up the wrapper disappears
          (`sm:contents`) and everything is one row as before. */}
      <div className="flex flex-wrap sm:flex-nowrap items-center gap-3 sm:gap-4 p-4">
        {/* Rank */}
        <div className="w-7 h-7 rounded-full bg-surface-muted text-text-muted text-xs font-bold flex items-center justify-center flex-shrink-0">
          {rank}
        </div>

        {/* Avatar (not on a phone, the name needs the room) */}
        <div className="hidden sm:flex w-10 h-10 rounded-full bg-gradient-to-br from-brand-blue/20 to-brand-blue/5 items-center justify-center flex-shrink-0">
          <Users size={16} className="text-brand-blue" />
        </div>

        {/* Info */}
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <p className="font-semibold text-text text-sm break-words">
              {/* Never the email instead of a missing name: it would let anyone contact them */}
              {profile.candidate_name ?? `Unidentified · ${profile.id.slice(0, 8)}`}
            </p>
            {profile.is_new && <NewBadge />}
            {profile.also_applied && <SamePersonBadge>Also applied for this job</SamePersonBadge>}
            <span className="text-xs text-text-muted capitalize flex items-center gap-1">
              {SOURCE_ICONS[profile.source] ?? '📎'} {SOURCE_LABELS[profile.source] ?? profile.source}
            </span>
          </div>
          <p className="text-xs text-text-muted mt-0.5">
            {profile.candidate_current_title ||
              (noteToShow(profile)
                ? noteToShow(profile)
                : `Added ${new Date(profile.created_at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })}`)
            }
          </p>
          <AgeLabel profile={profile} />
        </div>

        <div className="flex flex-wrap items-center gap-2 w-full sm:w-auto sm:contents">
        {/* Score */}
        <ScoreBadge score={profile.ai_score} failure={profile.ai_score_failure} />

        {/* Status, for this job */}
        <StatusBadge status={profile.status} />
        {profile.removed_from_pool && <RemovedBadge />}

        {/* Actions */}
        <div className="flex flex-wrap items-center gap-2 ml-auto sm:ml-0">
          {!['promoted', 'promoted_pending'].includes(profile.status) && (
            <div className="relative">
              <select value="" onChange={e => { if (e.target.value) onStatusChange(profile.id, e.target.value) }}
                className="appearance-none text-xs rounded-lg border border-border bg-white pl-2.5 pr-7 py-1.5 focus:outline-none focus:ring-1 focus:ring-brand-blue cursor-pointer">
                <option value="" disabled>Move to…</option>
                {STATUSES.filter(s => s !== profile.status && !['promoted', 'promoted_pending'].includes(s)).map(s => (
                  <option key={s} value={s}>{STATUS_CONFIG[s]?.label ?? s}</option>
                ))}
              </select>
              <ChevronDown size={10} className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-text-muted" />
            </div>
          )}

          {isAdmin && profile.status === 'shortlisted' && (
            <button onClick={() => onPromote(profile.id)}
              className="flex items-center gap-1 text-xs font-medium text-brand-blue hover:text-brand-blue-dark transition-colors">
              <UserPlus size={12} /> Promote
            </button>
          )}

          {profile.status === 'promoted_pending' && (
            <span className="text-xs text-amber-600 flex items-center gap-1">
              <Clock size={10} /> Invite sent
            </span>
          )}

          <CvAccessButton profile={profile} onOpen={onSeen} />

          {hasDetails && (
            <button onClick={toggleDetails}
              className="p-1.5 rounded-lg text-text-muted hover:text-brand-blue hover:bg-brand-blue/5 transition-colors"
              aria-label="Show details"
              aria-expanded={expanded}>
              <Brain size={14} />
            </button>
          )}
        </div>
        </div>
      </div>

      {/* Details panel — summary/skills are general (job-independent) and
          always shown when present; the fit assessment below is job-
          specific and only present when it's actually current for a job. */}
      {expanded && hasDetails && (
        <div className="border-t border-border bg-gradient-to-b from-surface-muted to-white px-5 py-4 space-y-3">
          {profile.summary && (
            <p className="text-sm text-text leading-relaxed">{profile.summary}</p>
          )}
          {profile.skills?.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {profile.skills.map((skill) => (
                <span key={skill} className="px-2 py-0.5 rounded-full bg-brand-blue/10 text-brand-blue text-xs">
                  {skill}
                </span>
              ))}
            </div>
          )}
          {profile.ai_fit_summary && (
            <p className="text-sm text-text leading-relaxed">{profile.ai_fit_summary}</p>
          )}
          <div className="grid sm:grid-cols-2 gap-3">
            {profile.ai_strengths?.length > 0 && (
              <div>
                <p className="text-xs font-semibold text-green-700 uppercase tracking-wide mb-1.5">Strengths</p>
                <ul className="space-y-1">
                  {profile.ai_strengths.map((s, i) => (
                    <li key={i} className="text-xs text-text flex items-start gap-1.5">
                      <span className="text-green-500 mt-0.5 flex-shrink-0">✓</span>{s}
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {profile.ai_weaknesses?.length > 0 && (
              <div>
                <p className="text-xs font-semibold text-amber-700 uppercase tracking-wide mb-1.5">Considerations</p>
                <ul className="space-y-1">
                  {profile.ai_weaknesses.map((w, i) => (
                    <li key={i} className="text-xs text-text flex items-start gap-1.5">
                      <span className="text-amber-500 mt-0.5 flex-shrink-0">·</span>{w}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

// ─── Pipeline Row (no-job pipeline view) ─────────────────────────────────────

function PipelineRow({ profile, isAdmin, onPromote, onInPoolChange, onSeen }) {
  const [expanded, setExpanded] = useState(false)
  const hasDetails = profile.summary || profile.skills?.length > 0
  const toggleDetails = () => {
    if (!expanded) onSeen?.(profile.id, profile.is_new)
    setExpanded((v) => !v)
  }

  return (
    <div className="rounded-xl border border-border bg-white hover:border-brand-blue/20 hover:shadow-sm transition-all group">
      {/* On a phone the badges and buttons drop onto a second line (the wrapper below) so the
          candidate's name has the whole first line. From `sm` up the wrapper disappears
          (`sm:contents`) and everything sits in one row as before. */}
      <div className="flex flex-wrap sm:flex-nowrap items-center gap-3 px-4 py-3">
        <div className="hidden sm:flex w-8 h-8 rounded-full bg-surface-muted items-center justify-center flex-shrink-0">
          <Users size={14} className="text-text-muted" />
        </div>
        <div className="flex-1 min-w-0">
          <p className="text-sm font-medium text-text break-words sm:truncate flex items-center gap-2">
            <span className="min-w-0 sm:truncate">
              {profile.candidate_name ?? `Unidentified · ${profile.id.slice(0, 8)}`}
            </span>
            {profile.is_new && <NewBadge />}
          </p>
          <p className="text-xs text-text-muted flex flex-wrap items-center gap-1.5 mt-0.5">
            <span>{SOURCE_ICONS[profile.source] ?? '📎'}</span>
            <span className="capitalize">{SOURCE_LABELS[profile.source] ?? profile.source}</span>
            {profile.candidate_current_title && <><span className="text-border">·</span><span>{profile.candidate_current_title}</span></>}
            {!profile.candidate_current_title && noteToShow(profile) && (
              <><span className="text-border">·</span><span className="truncate max-w-[140px]">{noteToShow(profile)}</span></>
            )}
          </p>
          <AgeLabel profile={profile} />
        </div>

        <div className="flex flex-wrap items-center gap-2 w-full sm:w-auto sm:contents">
        {/* A score belongs to a job, so this list shows none; only a CV that could not be read
            says so. */}
        {profile.ai_score_failure && (
          <span
            title={scoreFailureHelp(profile.ai_score_failure) ?? undefined}
            className={cn(
              'text-xs px-2 py-0.5 rounded-full border',
              matchScoreBand(null, profile.ai_score_failure).className
            )}
          >
            {matchScoreBand(null, profile.ai_score_failure).label}
          </span>
        )}

        {/* In the pool a CV's status is "removed" or a promotion step; new / shortlisted /
            archived belong to a job and are shown in that job's view. */}
        {['promoted', 'promoted_pending'].includes(profile.status) && <StatusBadge status={profile.status} />}
        {(profile.removed_from_pool ?? profile.status === 'archived') && <RemovedBadge />}

        {/* Hidden until hover on a desktop. A phone has no hover, so there the buttons are
            always shown (and a keyboard user reaches them through focus-within). */}
        <div className="flex flex-wrap items-center gap-2 ml-auto sm:ml-0 sm:opacity-0 sm:group-hover:opacity-100 sm:focus-within:opacity-100 transition-opacity">
          {/* Shortlisting is per job, so in the pool an admin can promote any CV still in it. */}
          {isAdmin && !['promoted', 'promoted_pending', 'archived'].includes(profile.status) && (
            <button onClick={() => onPromote(profile.id)}
              className="text-xs font-medium text-brand-blue hover:underline flex items-center gap-1">
              <UserPlus size={11} /> Promote
            </button>
          )}
          <CvAccessButton profile={profile} onOpen={onSeen} />
          {hasDetails && (
            <button onClick={toggleDetails}
              className="p-1.5 rounded-lg text-text-muted hover:text-brand-blue hover:bg-brand-blue/5 transition-colors"
              aria-label="Show details"
              aria-expanded={expanded}>
              <Brain size={14} />
            </button>
          )}
        </div>
        {/* Always shown: hidden until hover, employers could not find how to remove a CV. */}
        <PoolMembershipButton profile={profile} isAdmin={isAdmin} onInPoolChange={onInPoolChange} />
        </div>
      </div>

      {expanded && hasDetails && (
        <div className="border-t border-border bg-gradient-to-b from-surface-muted to-white px-5 py-4 space-y-3">
          {profile.summary && (
            <p className="text-sm text-text leading-relaxed">{profile.summary}</p>
          )}
          {profile.skills?.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {profile.skills.map((skill) => (
                <span key={skill} className="px-2 py-0.5 rounded-full bg-brand-blue/10 text-brand-blue text-xs">
                  {skill}
                </span>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

// ─── Promote Modal ────────────────────────────────────────────────────────────

function PromoteModal({ profileId, onClose, onDone }) {
  const [loading, setLoading] = useState(false)
  const [result, setResult] = useState(null)

  const handlePromote = async () => {
    setLoading(true)
    try {
      const { data } = await api.post(`/api/v1/talent-pool/${profileId}/promote`)
      setResult(data)
      if (data.status === 'invite_sent') onDone()
    } catch (err) {
      setResult({ status: 'error', message: err.response?.data?.detail ?? 'Promotion failed.' })
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="absolute inset-0 bg-black/40 backdrop-blur-sm" aria-hidden="true" />
      <div className="relative bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6 space-y-4" onClick={e => e.stopPropagation()}>
        <div className="w-12 h-12 rounded-xl bg-brand-blue/10 flex items-center justify-center mx-auto">
          <UserPlus size={22} className="text-brand-blue" />
        </div>
        <div className="text-center">
          <h3 className="font-semibold text-text text-base">Promote to Candidate</h3>
          <p className="text-sm text-text-muted mt-1">An invite email will be sent. The application is only created after they confirm.</p>
        </div>

        {!result ? (
          <div className="flex gap-2 pt-2">
            <Button variant="outline" onClick={onClose} className="flex-1">Cancel</Button>
            <Button onClick={handlePromote} disabled={loading} className="flex-1">
              {loading ? 'Sending…' : 'Send Invite'}
            </Button>
          </div>
        ) : result.status === 'invite_sent' ? (
          <div className="space-y-3">
            <div className="flex items-center gap-2 rounded-lg bg-green-50 border border-green-200 px-3 py-2.5 text-sm text-green-700">
              <CheckCircle2 size={16} /> Invite sent successfully.
            </div>
            <Button className="w-full" onClick={onClose}>Done</Button>
          </div>
        ) : result.status === 'conflict' ? (
          <div className="space-y-3">
            <div className="rounded-lg bg-amber-50 border border-amber-200 px-3 py-2.5 text-sm text-amber-800">
              <strong>{result.conflict_email}</strong> already has an active account. Manual review required.
            </div>
            <Button variant="outline" className="w-full" onClick={onClose}>Close</Button>
          </div>
        ) : (
          <div className="space-y-3">
            <div className="rounded-lg bg-red-50 border border-red-200 px-3 py-2.5 text-sm text-red-700">{result.message}</div>
            <Button variant="outline" className="w-full" onClick={onClose}>Close</Button>
          </div>
        )}
      </div>
    </div>
  )
}

// ─── Stats Bar ────────────────────────────────────────────────────────────────

// The score figures are shown only for a job's pipeline: a score belongs to a job.
function StatsBar({ profiles, hasJob }) {
  const total = profiles.length
  const scored = profiles.filter(p => p.ai_score != null).length
  const shortlisted = profiles.filter(p => p.status === 'shortlisted').length
  const avgScore = scored > 0
    ? Math.round(profiles.filter(p => p.ai_score != null).reduce((s, p) => s + p.ai_score, 0) / scored)
    : null

  return (
    <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
      {[
        { label: 'Total profiles', value: total, icon: Users, color: 'text-brand-blue' },
        hasJob && { label: 'Scored', value: scored, icon: BarChart3, color: 'text-green-600' },
        { label: 'Shortlisted', value: shortlisted, icon: Star, color: 'text-amber-600' },
        hasJob && { label: 'Avg. match score', value: avgScore != null ? `${avgScore}` : ' - ', icon: Brain, color: 'text-purple-600' },
      ].filter(Boolean).map(({ label, value, icon: Icon, color }) => (
        <div key={label} className="rounded-xl border border-border bg-white px-4 py-3 flex items-center gap-3">
          <div className={cn('w-8 h-8 rounded-lg bg-current/10 flex items-center justify-center flex-shrink-0', color.replace('text-', 'bg-').replace('600', '100').replace('blue', 'blue/10'))}>
            <Icon size={16} className={color} />
          </div>
          <div>
            <p className="text-lg font-bold text-text leading-none">{value}</p>
            <p className="text-xs text-text-muted mt-0.5">{label}</p>
          </div>
        </div>
      ))}
    </div>
  )
}

// ─── Main Page ────────────────────────────────────────────────────────────────

export default function TalentPoolPage() {
  const { user } = useAuth()
  useReportStep('talent_pool')
  const { show, ToastContainer } = useToast()
  const isAdmin = user?.role === 'ADMIN'
  const [searchParams] = useSearchParams()

  const [profiles, setProfiles] = useState([])
  const [cursor, setCursor] = useState(null)
  const [loading, setLoading] = useState(true)
  const [jobs, setJobs] = useState([])

  // Filters - seed from URL params so external links can pre-filter
  const [activeJob, setActiveJob] = useState(() => searchParams.get('job_id') ?? '')
  const [statusFilter, setStatusFilter] = useState(() => searchParams.get('status') ?? '')
  const [sourceFilter, setSourceFilter] = useState(() => searchParams.get('source') ?? '')
  const [search, setSearch] = useState('')
  const filters = useTalentPoolFilters()
  const { toParams } = filters

  // UI state
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [promoteId, setPromoteId] = useState(null)
  const [scoring, setScoring] = useState(false)
  // CVs added since the employer first used the markers that they have not opened, and whether
  // the list shows only those.
  const [newCount, setNewCount] = useState(0)
  const [onlyNew, setOnlyNew] = useState(false)

  const mode = activeJob ? 'job' : 'pipeline'

  const loadNewCount = useCallback(() => {
    api.get('/api/v1/talent-pool/new-count')
      .then(({ data }) => setNewCount(data.count ?? 0))
      .catch(() => {})
  }, [])

  const loadProfiles = useCallback(async (reset = true) => {
    setLoading(true)
    try {
      const params = { limit: 50 }
      if (statusFilter) params.status = statusFilter
      if (sourceFilter) params.source = sourceFilter
      if (activeJob) params.job_id = activeJob
      if (onlyNew) params.unseen = true
      Object.assign(params, toParams(Boolean(activeJob)))
      if (!reset && cursor) params.cursor = cursor
      const { data } = await api.get('/api/v1/talent-pool', { params })
      const items = data.items ?? []
      setProfiles(prev => reset ? items : [...prev, ...items])
      setCursor(data.next_cursor ?? null)
    } catch {
      show('Failed to load talent pool', 'error')
    } finally {
      setLoading(false)
    }
  }, [statusFilter, sourceFilter, activeJob, onlyNew, toParams, cursor])

  useEffect(() => { loadProfiles(true) }, [statusFilter, sourceFilter, activeJob, onlyNew, toParams])
  useEffect(() => { loadNewCount() }, [loadNewCount])

  // The employer opened a CV or its details: it stops being new. The screen updates at once, and
  // the server is told in the background (a failure only means it shows as new again later).
  // `wasNew` is what the row on screen showed when it was opened.
  const handleSeen = useCallback((profileId, wasNew) => {
    if (!wasNew) return
    setProfiles((prev) => prev.map((p) => (p.id === profileId ? { ...p, is_new: false } : p)))
    setNewCount((count) => Math.max(0, count - 1))
    api.post(`/api/v1/talent-pool/${profileId}/seen`).catch(() => loadNewCount())
  }, [loadNewCount])

  useEffect(() => {
    let cancelled = false
    // "all", because the default bucket is "active" and would hide a draft: an
    // interview-only job, or one still awaiting approval, can have CVs attached too.
    api.get('/api/v1/jobs/mine', { params: { limit: 100, filter: 'all' } })
      .then(async ({ data }) => {
        let items = data.items ?? []
        // The job in the address may not be one of this user's own (an admin
        // working on a client's job), so fetch it by id and include it.
        const wanted = searchParams.get('job_id')
        if (wanted && !items.some((j) => j.id === wanted)) {
          try {
            const { data: job } = await api.get(`/api/v1/jobs/${wanted}`)
            items = [job, ...items]
          } catch {
            // Not available to this user: leave it out of the list.
          }
        }
        if (!cancelled) setJobs(items)
      })
      .catch(() => {})
    return () => { cancelled = true }
  }, [searchParams])

  // A status is for one job: the job being viewed.
  const handleStatusChange = async (profileId, newStatus) => {
    try {
      await api.patch(`/api/v1/talent-pool/${profileId}/status`, { status: newStatus, job_id: activeJob })
      setProfiles(prev => prev.map(p => p.id === profileId ? { ...p, status: newStatus } : p))
    } catch (err) { show(err.response?.data?.message ?? 'Failed to update status', 'error') }
  }

  const handleInPoolChange = async (profileId, returnToPool) => {
    // A CV can be on several jobs, and removing it counts for all of them: say so first.
    const jobCount = profiles.find(p => p.id === profileId)?.pipeline_job_count ?? 0
    if (!returnToPool && !window.confirm(
      (jobCount > 1
        ? `This CV is on ${jobCount} jobs. Remove it from the pool for all of them?`
        : 'Remove this candidate from the pool?')
      + ' They will no longer show in matches or search, or be picked for new shortlists. You can return them later.'
    )) return
    try {
      const action = returnToPool ? 'return-to-pool' : 'remove-from-pool'
      const { data } = await api.post(`/api/v1/talent-pool/${profileId}/${action}`)
      setProfiles(prev => prev.map(p => p.id === profileId
        ? { ...p, status: data.status, removed_from_pool: data.removed_from_pool }
        : p))
    } catch (err) {
      show(err.response?.data?.message ?? 'Failed to update the candidate', 'error')
    }
  }

  // The status filters differ: per job in a job's view, "removed" and promotion in the pool, so
  // a job's filter that the pool does not have is dropped when leaving the job.
  const chooseJob = (jobId) => {
    if (!jobId && statusFilter && !POOL_STATUS_FILTERS.some(f => f.value === statusFilter)) {
      setStatusFilter('')
    }
    setActiveJob(jobId)
  }

  const handleScoreAgainstJob = async () => {
    if (!activeJob) return
    setScoring(true)
    try {
      const { data } = await api.post(`/api/v1/talent-pool/score-against-job?job_id=${activeJob}`)
      show(`Queued scoring for ${data.queued} profile${data.queued !== 1 ? 's' : ''}. Results will appear shortly.`, 'success')
      setTimeout(() => loadProfiles(true), 3000)
    } catch (err) { show(err.response?.data?.message ?? 'Failed to trigger scoring', 'error') }
    finally { setScoring(false) }
  }

  // Client-side search filter
  const filtered = profiles.filter(p => {
    if (!search) return true
    const q = search.toLowerCase()
    return (
      (p.candidate_name ?? '').toLowerCase().includes(q) ||
      p.source.toLowerCase().includes(q) ||
      (p.source_note ?? '').toLowerCase().includes(q)
    )
  })

  const activeJobTitle = jobs.find(j => j.id === activeJob)?.title
  const hasActiveFilters = Boolean(statusFilter || sourceFilter || onlyNew || filters.isFiltered(mode === 'job'))
  const clearFilters = () => {
    setStatusFilter('')
    setSourceFilter('')
    setOnlyNew(false)
    filters.clear()
  }

  return (
    <div className="min-h-screen flex flex-col bg-surface-muted">
      <Navbar />
      <ToastContainer />

      <main className="flex-1 pt-16">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10 space-y-6">

          {/* Page header */}
          <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-4">
            <div>
              <p className="text-xs font-semibold text-brand-blue uppercase tracking-widest mb-1">Recruitment Intelligence</p>
              <h1 className="text-2xl font-bold text-text">Talent Pool</h1>
              <p className="text-sm text-text-muted mt-1">
                {mode === 'job'
                  ? `Showing candidates ranked against ${activeJobTitle ?? 'selected job'}`
                  : 'Browse your talent pipeline - select a job to see rankings'}
              </p>
            </div>
            <div className="flex items-center gap-2">
              {mode === 'job' && (
                <Button variant="outline" size="sm" onClick={handleScoreAgainstJob} disabled={scoring}
                  className="flex items-center gap-1.5">
                  <Zap size={13} className={scoring ? 'animate-pulse' : ''} />
                  {scoring ? 'Scoring…' : 'Score all'}
                </Button>
              )}
              <Button onClick={() => setDrawerOpen(true)} size="sm" className="flex items-center gap-1.5">
                <Upload size={13} /> Add CV
              </Button>
            </div>
          </div>

          {/* Job selector - the primary control */}
          <div className="rounded-xl border border-border bg-white p-4">
            <div className="flex flex-col sm:flex-row items-start sm:items-center gap-3">
              <div className="flex items-center gap-2 flex-shrink-0">
                <Briefcase size={16} className="text-brand-blue" />
                <span className="text-sm font-medium text-text">View against job:</span>
              </div>
              <div className="relative flex-1 max-w-sm">
                <select value={activeJob} onChange={e => chooseJob(e.target.value)}
                  className="w-full text-sm rounded-lg border border-border px-3 py-2 pr-8 appearance-none focus:outline-none focus:ring-2 focus:ring-brand-blue bg-white">
                  <option value="">Pipeline view (no job selected)</option>
                  <JobOptions jobs={jobs} selectedId={activeJob} />
                </select>
                <ChevronDown size={14} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-text-muted" />
              </div>
              {mode === 'job' && (
                <span className="text-xs text-brand-blue bg-brand-blue/10 px-2.5 py-1 rounded-full font-medium flex items-center gap-1">
                  <TrendingUp size={11} /> {filters.sortBy === 'score' ? 'Ranked by match score' : 'Newest first'}
                </span>
              )}
              {mode === 'pipeline' && (
                <span className="text-xs text-text-muted bg-surface-muted px-2.5 py-1 rounded-full border border-border">
                  Select a job to enable ranking
                </span>
              )}
            </div>
          </div>

          {mode === 'job' && (
            <ShortlistFromPool key={activeJob} jobId={activeJob} onFinished={() => loadProfiles(true)} />
          )}

          {/* Stats */}
          {profiles.length > 0 && <StatsBar profiles={profiles} hasJob={mode === 'job'} />}

          {/* Filters + search */}
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative flex-1 min-w-[200px] max-w-xs">
              <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-text-muted" />
              <input value={search} onChange={e => setSearch(e.target.value)}
                placeholder="Search profiles…"
                className="w-full text-sm rounded-lg border border-border pl-9 pr-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-blue" />
            </div>
            <div className="flex flex-wrap items-center gap-2 ml-auto">
              <Filter size={14} className="text-text-muted" />
              <TalentPoolFilterControls filters={filters} hasJob={mode === 'job'} />
              <select value={statusFilter} onChange={e => setStatusFilter(e.target.value)}
                className="text-sm rounded-lg border border-border px-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-blue">
                <option value="">All statuses</option>
                {mode === 'job'
                  ? STATUSES.map(s => <option key={s} value={s}>{STATUS_CONFIG[s]?.label ?? s}</option>)
                  : POOL_STATUS_FILTERS.map(f => <option key={f.value} value={f.value}>{f.label}</option>)}
              </select>
              <select value={sourceFilter} onChange={e => setSourceFilter(e.target.value)}
                className="text-sm rounded-lg border border-border px-3 py-2 focus:outline-none focus:ring-2 focus:ring-brand-blue">
                <option value="">All sources</option>
                {SOURCES.map(s => <option key={s} value={s}>{SOURCE_ICONS[s]} {SOURCE_LABELS[s] ?? s}</option>)}
              </select>
              <button onClick={() => loadProfiles(true)} aria-label="Refresh"
                className="p-2 rounded-lg border border-border text-text-muted hover:bg-white hover:text-text transition-colors">
                <RefreshCw size={14} className={loading ? 'animate-spin' : ''} />
              </button>
            </div>
          </div>

          <MinScoreNote filters={filters} hasJob={mode === 'job'} />

          {/* New CVs: a nudge to look at what has arrived since they were last opened, and a way
              to see only those. Shown while there are any, or while the list is filtered to them. */}
          {(newCount > 0 || onlyNew) && (
            <div
              role="status"
              data-testid="new-cvs-banner"
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-brand-blue/30 bg-brand-blue/5 px-4 py-2.5"
            >
              <p className="text-sm text-text">
                {onlyNew
                  ? 'Showing only the CVs you have not opened yet.'
                  : `${newCount} new CV${newCount === 1 ? '' : 's'} you have not opened yet.`}
              </p>
              <button
                type="button"
                onClick={() => setOnlyNew((v) => !v)}
                className="rounded-lg border border-brand-blue px-3 py-1 text-xs font-semibold text-brand-blue hover:bg-brand-blue/10 transition-colors"
              >
                {onlyNew ? 'Show all CVs' : 'Show new only'}
              </button>
            </div>
          )}

          {/* Content */}
          {loading && profiles.length === 0 ? (
            <div className="space-y-3">
              {Array.from({ length: 5 }).map((_, i) => (
                <div key={i} className="h-20 rounded-xl bg-white border border-border animate-pulse" />
              ))}
            </div>
          ) : filtered.length === 0 ? (
            <div className="text-center py-20 rounded-xl border border-dashed border-border bg-white">
              <div className="w-14 h-14 rounded-xl bg-surface-muted flex items-center justify-center mx-auto mb-3">
                <Users size={24} className="text-text-muted" />
              </div>
              <p className="font-semibold text-text mb-1">
                {hasActiveFilters ? 'No profiles match these filters' : 'No profiles found'}
              </p>
              <p className="text-sm text-text-muted mb-4">
                {hasActiveFilters
                  ? 'Try a wider date range or a lower minimum score.'
                  : mode === 'job'
                    ? 'Upload CVs with this job attached, or click "Score all" to rank existing pipeline profiles.'
                    : 'Start building your pipeline by uploading a CV.'}
              </p>
              {hasActiveFilters ? (
                <Button size="sm" variant="outline" onClick={clearFilters}>Clear filters</Button>
              ) : (
                <Button size="sm" onClick={() => setDrawerOpen(true)}>
                  <Upload size={13} className="mr-1.5" /> Add first CV
                </Button>
              )}
            </div>
          ) : mode === 'job' ? (
            <div className="space-y-3">
              {filtered.map((p, i) => (
                <CandidateCard
                  key={p.id}
                  profile={p}
                  rank={i + 1}
                  isAdmin={isAdmin}
                  onPromote={setPromoteId}
                  onStatusChange={handleStatusChange}
                  onSeen={handleSeen}
                />
              ))}
            </div>
          ) : (
            <div className="space-y-2">
              {filtered.map(p => (
                <PipelineRow
                  key={p.id}
                  profile={p}
                  isAdmin={isAdmin}
                  onPromote={setPromoteId}
                  onInPoolChange={handleInPoolChange}
                  onSeen={handleSeen}
                />
              ))}
            </div>
          )}

          {/* Load more */}
          {cursor && (
            <div className="flex justify-center pt-2">
              <Button variant="outline" onClick={() => loadProfiles(false)} disabled={loading}>
                {loading ? 'Loading…' : 'Load more'}
              </Button>
            </div>
          )}
        </div>
      </main>

      <UploadDrawer
        open={drawerOpen}
        onClose={() => setDrawerOpen(false)}
        onUploaded={() => loadProfiles(true)}
        jobs={jobs}
        defaultJobId={activeJob}
      />

      {promoteId && (
        <PromoteModal
          profileId={promoteId}
          onClose={() => setPromoteId(null)}
          onDone={() => { setPromoteId(null); loadProfiles(true) }}
        />
      )}

      <Footer />
    </div>
  )
}
