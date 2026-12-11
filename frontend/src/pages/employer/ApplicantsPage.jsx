import { Fragment, useState, useEffect, useCallback } from 'react'
import { useParams, useSearchParams, Link } from 'react-router-dom'
import {
  User, ArrowLeft, ChevronDown, X,
  Share2, Link as LinkIcon, Copy, Check as CheckIcon,
  Upload, CheckCircle2, AlertCircle, Users, Brain, BarChart3, Sparkles, Coins,
  Eye, FileText, CalendarCheck, Send, PlayCircle, Pencil, ListOrdered, Scale,
} from 'lucide-react'
import Navbar from '@/components/layout/Navbar'
import Footer from '@/components/layout/Footer'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import api from '@/lib/api'
import { matchScoreBand, scoreFailureHelp } from '@/lib/matchScore'
import { useTalentMatches } from '@/hooks/useTalentMatches'
import { useCredits } from '@/hooks/useCredits'
import { useSavedCandidates } from '@/hooks/useSavedCandidates'
import { useInterviewList } from '@/hooks/useInterviewList'
import CandidateProfilePanel from '@/components/candidates/CandidateProfilePanel'
import SourcedCvModal from '@/components/employer/SourcedCvModal'
import CandidateActionModal from '@/components/employer/CandidateActionModal'
import InviteByEmailForm from '@/components/employer/InviteByEmailForm'
import ScoringProfileModal from '@/components/employer/ScoringProfileModal'
import TalentMatchCard from '@/components/employer/TalentMatchCard'
import { AgeLabel, MinScoreNote, TalentPoolFilterControls } from '@/components/employer/TalentPoolFilters'
import { useTalentPoolFilters } from '@/hooks/useTalentPoolFilters'
import SaveHeartButton from '@/components/employer/SaveHeartButton'
import InterviewListButton from '@/components/employer/InterviewListButton'
import InterviewBriefSetupModal from '@/components/employer/InterviewBriefSetupModal'
import InterviewQuestionsModal from '@/components/employer/InterviewQuestionsModal'
import InterviewDetailModal from '@/components/employer/InterviewDetailModal'
import ShareInterviewResults from '@/components/employer/ShareInterviewResults'
import PlanUpgradeLink from '@/components/PlanUpgradeLink'
import { isPlanLimitMessage } from '@/lib/planErrors'
import { interviewUnavailableMessage } from '@/lib/interviewErrors'
import { interviewPricingNote } from '@/lib/interviewPricing'
import { useReportStep } from '@/hooks/useOnboarding'
import { useRescore } from '@/hooks/useRescore'
import { describeRescore } from '@/lib/rescore'
import RescoreBar from '@/components/employer/RescoreBar'
import NewBadge from '@/components/employer/NewBadge'
import SamePersonBadge from '@/components/employer/SamePersonBadge'
import NotOpenedTab from '@/components/employer/NotOpenedTab'
import CandidateNameEditor from '@/components/employer/CandidateNameEditor'
import ScoreVisibilityToggle from '@/components/employer/ScoreVisibilityToggle'

// ─── Status config ────────────────────────────────────────────────────────────

const STATUS_BADGE = {
  SUBMITTED:    'bg-blue-100 text-blue-700',
  REVIEWING:    'bg-amber-100 text-amber-700',
  SHORTLISTED:  'bg-green-100 text-green-700',
  INTERVIEWING: 'bg-purple-100 text-purple-700',
  REJECTED:     'bg-red-100 text-red-600',
  HIRED:        'bg-emerald-100 text-emerald-800',
  WITHDRAWN:    'bg-gray-100 text-gray-500',
}

const STATUS_LABELS = {
  SUBMITTED:    'Submitted',
  REVIEWING:    'Reviewing',
  SHORTLISTED:  'Shortlisted',
  INTERVIEWING: 'Interviewing',
  REJECTED:     'Rejected',
  HIRED:        'Hired',
  WITHDRAWN:    'Withdrawn',
}

// Valid next statuses per current status (mirrors backend VALID_TRANSITIONS)
const TRANSITIONS = {
  SUBMITTED:    ['REVIEWING', 'REJECTED'],
  REVIEWING:    ['SHORTLISTED', 'REJECTED'],
  SHORTLISTED:  ['INTERVIEWING', 'HIRED', 'REJECTED'],
  INTERVIEWING: ['HIRED', 'REJECTED'],
  HIRED:        [],
  REJECTED:     [],
  WITHDRAWN:    [],
}

const FILTER_TABS = ['all', 'SUBMITTED', 'REVIEWING', 'SHORTLISTED', 'INTERVIEWING', 'HIRED', 'REJECTED', 'WITHDRAWN']

const SORT_OPTIONS = [
  { value: 'ai_score', label: 'Match score' },
  { value: 'date', label: 'Date Applied' },
  { value: 'match_score', label: 'Match Score' },
]

function StatusBadge({ status }) {
  if (!status) return null
  return (
    <span className={cn(
      'inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium',
      STATUS_BADGE[status] ?? 'bg-gray-100 text-gray-600'
    )}>
      {STATUS_LABELS[status] ?? status}
    </span>
  )
}

function formatDate(isoString) {
  if (!isoString) return ''
  return new Date(isoString).toLocaleDateString('en-GB', {
    day: 'numeric', month: 'short', year: 'numeric',
  })
}

// ─── AI score badge ───────────────────────────────────────────────────────────

function AiScoreBadge({ score, failure, onRescore, fitSummary, strengths, weaknesses, onOpen }) {
  const [open, setOpen] = useState(false)
  const [rescoring, setRescoring] = useState(false)
  const [btnRef, setBtnRef] = useState(null)
  const hasScore = score !== null && score !== undefined
  const band = matchScoreBand(score, failure)
  // No score because it could not be read or scored: the panel says why.
  const failureHelp = hasScore ? null : scoreFailureHelp(failure)

  // Position the panel relative to the button using a fixed overlay
  const btnRect = btnRef?.getBoundingClientRect()
  // The panel is 288px wide (w-72). Its right edge lines up with the button, but it is
  // kept at least 8px inside the screen, so on a phone it cannot open off the left edge.
  const PANEL_WIDTH = 288
  const panelLeft = btnRect
    ? Math.max(8, Math.min(btnRect.right - PANEL_WIDTH, window.innerWidth - PANEL_WIDTH - 8))
    : 8

  return (
    <div className="relative flex-shrink-0">
      <button
        ref={setBtnRef}
        type="button"
        onClick={() => { if (!open) onOpen?.(); setOpen((v) => !v) }}
        title={hasScore ? 'Match score (click for reasoning)' : (failureHelp ?? 'Match score not yet computed')}
        aria-label={`Match score: ${band.label}`}
        className={cn(
          'flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold border cursor-pointer whitespace-nowrap',
          band.className
        )}
      >
        {band.label}
      </button>

      {open && (hasScore || failureHelp) && btnRect && (
        <>
          {/* Click-away backdrop */}
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} aria-hidden="true" />
          <div
            className="fixed z-50 w-72 max-w-[calc(100vw-1rem)] rounded-xl border border-border bg-white shadow-xl p-4 space-y-3 text-sm overflow-y-auto"
            style={{
              top: btnRect.bottom + 8,
              left: panelLeft,
              maxHeight: `calc(100vh - ${btnRect.bottom + 24}px)`,
            }}
            role="dialog"
            aria-label="Fit reasoning"
          >
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="absolute top-3 right-3 text-text-muted hover:text-text"
              aria-label="Close"
            >
              <X size={14} />
            </button>

            <div className="flex items-center justify-between">
              <span className={cn('px-2 py-0.5 rounded-full text-xs font-semibold border', band.className)}>
                {band.label}
              </span>
              {hasScore && <span className="text-[10px] text-text-muted">raw: {score}/100</span>}
            </div>
            {failureHelp && (
              <p className="text-xs text-text leading-relaxed">{failureHelp}</p>
            )}
            {failureHelp && onRescore && (
              <button
                type="button"
                disabled={rescoring}
                onClick={async () => {
                  setRescoring(true)
                  try { await onRescore() } finally { setRescoring(false); setOpen(false) }
                }}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-brand-blue text-brand-blue hover:bg-brand-blue hover:text-white transition-colors disabled:opacity-50 cursor-pointer"
              >
                {rescoring ? 'Starting…' : 'Rescore this candidate'}
              </button>
            )}
            {hasScore && (
              <p className="text-[10px] text-text-muted leading-relaxed">
                Reflects how closely this candidate's experience matches the role, rather than a pass or fail score.
              </p>
            )}

            {fitSummary && (
              <p className="text-text text-xs leading-relaxed">{fitSummary}</p>
            )}

            {strengths?.length > 0 && (
              <div>
                <p className="text-[10px] font-bold uppercase tracking-wide text-green-600 mb-1">Strengths</p>
                <ul className="space-y-1">
                  {strengths.map((s, i) => (
                    <li key={i} className="text-xs text-text flex gap-1.5">
                      <span className="text-green-500 mt-0.5">✓</span>{s}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {weaknesses?.length > 0 && (
              <div>
                <p className="text-[10px] font-bold uppercase tracking-wide text-red-500 mb-1">Gaps</p>
                <ul className="space-y-1">
                  {weaknesses.map((w, i) => (
                    <li key={i} className="text-xs text-text flex gap-1.5">
                      <span className="text-red-400 mt-0.5">·</span>{w}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  )
}

// ─── Share with client modal ──────────────────────────────────────────────────

function ShareModal({ jobId, onClose }) {
  const [expiryDays, setExpiryDays] = useState(30)
  const [discloseNames, setDiscloseNames] = useState(false)
  const [showCv, setShowCv] = useState(false)
  const [generating, setGenerating] = useState(false)
  const [generatedUrl, setGeneratedUrl] = useState(null)
  const [copied, setCopied] = useState(false)
  const [tokens, setTokens] = useState([])
  const [loadingTokens, setLoadingTokens] = useState(true)
  const [revoking, setRevoking] = useState(null)
  const baseUrl = window.location.origin

  useEffect(() => {
    setLoadingTokens(true)
    api.get(`/api/v1/jobs/${jobId}/access-tokens`)
      .then(({ data }) => setTokens(data))
      .catch(() => {})
      .finally(() => setLoadingTokens(false))
  }, [jobId])

  const handleGenerate = async () => {
    setGenerating(true)
    try {
      const { data } = await api.post(`/api/v1/jobs/${jobId}/access-tokens`, {
        expires_in_days: expiryDays,
        disclose_names: discloseNames,
        show_cv: showCv,
      })
      const url = `${baseUrl}/shared/jobs/${data.token}`
      setGeneratedUrl(url)
      setTokens((prev) => [data, ...prev])
    } catch {
      // surface error inline
    } finally {
      setGenerating(false)
    }
  }

  const handleCopy = async () => {
    if (!generatedUrl) return
    await navigator.clipboard.writeText(generatedUrl)
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  const handleRevoke = async (tokenId) => {
    setRevoking(tokenId)
    try {
      await api.patch(`/api/v1/jobs/access-tokens/${tokenId}/revoke`)
      setTokens((prev) => prev.map((t) => t.id === tokenId ? { ...t, is_active: false } : t))
    } catch {
      // silent
    } finally {
      setRevoking(null)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="absolute inset-0 bg-black/40" aria-hidden="true" />
      <div
        className="relative w-full max-w-md bg-white rounded-2xl shadow-2xl p-6 space-y-5"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Share applicant list with client"
      >
        <div className="flex items-center justify-between">
          <h2 className="font-semibold text-text">Share with client</h2>
          <button type="button" onClick={onClose} aria-label="Close" className="text-text-muted hover:text-text">
            <X size={18} />
          </button>
        </div>

        {/* Config */}
        <div className="space-y-4">
          <div>
            <label className="text-xs font-medium text-text-muted block mb-1.5">Link expires after</label>
            <select
              value={expiryDays}
              onChange={(e) => setExpiryDays(Number(e.target.value))}
              className="w-full rounded-lg border border-border px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-brand-blue"
            >
              {[7, 14, 30, 60, 90].map((d) => (
                <option key={d} value={d}>{d} days</option>
              ))}
            </select>
          </div>

          <div className="flex items-start gap-3">
            <input
              type="checkbox"
              id="disclose-names"
              checked={discloseNames}
              onChange={(e) => setDiscloseNames(e.target.checked)}
              className="mt-0.5 accent-brand-blue"
            />
            <div>
              <label htmlFor="disclose-names" className="text-sm font-medium text-text cursor-pointer">
                Include candidate names
              </label>
              <p className="text-xs text-text-muted mt-0.5">
                Names will only appear for candidates who have given sharing consent. Others will display as initials.
              </p>
            </div>
          </div>

          <div className="flex items-start gap-3">
            <input
              type="checkbox"
              id="show-cv"
              checked={showCv}
              onChange={(e) => setShowCv(e.target.checked)}
              className="mt-0.5 accent-brand-blue"
            />
            <div>
              <label htmlFor="show-cv" className="text-sm font-medium text-text cursor-pointer">
                Include CV downloads
              </label>
              <p className="text-xs text-text-muted mt-0.5">
                Lets the client download CVs. Registered candidates require sharing consent, while sourced and external CVs are always included.
              </p>
            </div>
          </div>

          <button
            type="button"
            onClick={handleGenerate}
            disabled={generating}
            className="w-full rounded-lg bg-brand-blue text-white py-2.5 text-sm font-medium hover:bg-brand-blue/90 disabled:opacity-50 transition-colors"
          >
            {generating ? 'Generating…' : 'Generate link'}
          </button>
        </div>

        {/* Generated URL */}
        {generatedUrl && (
          <div className="rounded-lg border border-green-200 bg-green-50 p-3 space-y-2">
            <p className="text-xs font-medium text-green-700">Link ready</p>
            <div className="flex items-center gap-2">
              <input
                readOnly
                value={generatedUrl}
                className="flex-1 text-xs bg-white border border-border rounded px-2 py-1.5 truncate"
              />
              <button
                type="button"
                onClick={handleCopy}
                className="flex items-center gap-1 px-3 py-1.5 rounded-lg border border-border text-xs text-text hover:bg-surface-muted transition-colors"
              >
                {copied ? <CheckIcon size={12} className="text-green-600" /> : <Copy size={12} />}
                {copied ? 'Copied' : 'Copy'}
              </button>
            </div>
          </div>
        )}

        {/* Active tokens list */}
        {tokens.length > 0 && (
          <div className="space-y-2">
            <p className="text-xs font-semibold text-text-muted uppercase tracking-wide">Active links</p>
            {tokens.map((t) => (
              <div key={t.id} className="flex items-center justify-between text-xs rounded-lg border border-border px-3 py-2">
                <div className="flex items-center gap-2 min-w-0">
                  <LinkIcon size={11} className={t.is_active ? 'text-green-500' : 'text-gray-400'} />
                  <span className="text-text-muted truncate">
                    Expires {new Date(t.expires_at).toLocaleDateString()}
                    {t.disclose_names && ' · Names on'}
                    {t.show_cv && ' · CVs on'}
                  </span>
                  {!t.is_active && (
                    <span className="px-1.5 py-0.5 rounded bg-gray-100 text-gray-500 text-[10px]">Revoked</span>
                  )}
                </div>
                {t.is_active && (
                  <button
                    type="button"
                    onClick={() => handleRevoke(t.id)}
                    disabled={revoking === t.id}
                    className="text-red-500 hover:text-red-700 ml-2 disabled:opacity-40"
                  >
                    {revoking === t.id ? '…' : 'Revoke'}
                  </button>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

// ─── Send AI interview invite prompt (triggered by moving status to Interviewing) ──

function SendInterviewInvitePrompt({
  candidateName, jobId, candidateProfileId, hasInterviewBrief,
  interviewList, onJobUpdated, onClose, onSent,
}) {
  const [showBriefModal, setShowBriefModal] = useState(!hasInterviewBrief)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState(null)

  const handleSend = async () => {
    if (sending) return
    setSending(true)
    setError(null)
    try {
      const addResult = await interviewList.toggle({ candidateProfileId })
      const talentPoolProfileId = addResult?.talent_pool_profile_id
      if (!talentPoolProfileId) {
        setError('Something went wrong')
        return
      }
      const { data } = await api.post(
        `/api/v1/interviews/${talentPoolProfileId}/send-invite`,
        null,
        { params: { job_id: jobId } }
      )
      if (data.sent) {
        onSent?.()
        onClose()
      } else {
        setError(data.reason)
      }
    } catch (err) {
      setError(interviewUnavailableMessage(err) ?? 'Something went wrong')
    } finally {
      setSending(false)
    }
  }

  if (showBriefModal) {
    return (
      <InterviewBriefSetupModal
        jobId={jobId}
        onClose={onClose}
        onSaved={(updatedJob) => {
          onJobUpdated?.(updatedJob)
          setShowBriefModal(false)
        }}
      />
    )
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
      <div className="w-full max-w-md rounded-xl border border-border bg-white p-6 space-y-4">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h2 className="text-lg font-bold text-text">Send interview invite?</h2>
            <p className="text-sm text-text-muted mt-1">
              {candidateName} will get an email invite to a live video interview for this role.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="text-text-muted hover:text-text flex-shrink-0"
            aria-label="Close"
          >
            <X size={18} />
          </button>
        </div>

        {error && <p className="text-xs text-red-600">Failed: {error}</p>}

        <div className="flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="px-3 py-1.5 rounded-lg text-xs font-semibold text-text-muted hover:bg-surface-muted transition-colors"
          >
            Skip
          </button>
          <button
            type="button"
            onClick={handleSend}
            disabled={sending}
            className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-brand-blue text-white hover:bg-brand-blue/90 transition-colors disabled:opacity-50"
          >
            {sending ? 'Sending…' : 'Send interview invite'}
          </button>
        </div>
      </div>
    </div>
  )
}

// ─── Applicant card ───────────────────────────────────────────────────────────

function ApplicantCard({ application, jobId, job, onJobUpdated, onError, savedCandidates, interviewList, onRescore, onSeen }) {
  const [status, setStatus] = useState(application.status)
  const [updating, setUpdating] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [profileOpen, setProfileOpen] = useState(false)
  const [showInvitePrompt, setShowInvitePrompt] = useState(false)
  const [aiInviteSentOverride, setAiInviteSentOverride] = useState(false)

  const nextStatuses = TRANSITIONS[status] ?? []
  const isTerminal = nextStatuses.length === 0
  const hasAiInterview = aiInviteSentOverride || application.has_ai_interview

  const handleStatusChange = async (e) => {
    const newStatus = e.target.value
    if (!newStatus) return
    const prev = status
    setStatus(newStatus) // optimistic update
    setUpdating(true)
    try {
      await api.patch(`/api/v1/applications/${application.id}/status`, { new_status: newStatus })
      if (
        newStatus === 'INTERVIEWING'
        && job // still loading? skip rather than guess hasInterviewBrief wrong
        && application.candidate_profile_id
        && interviewList
        && !interviewList.isOnList({ candidateProfileId: application.candidate_profile_id })
      ) {
        setShowInvitePrompt(true)
      }
    } catch {
      setStatus(prev) // revert on failure
      onError('Failed to update status. Please try again.')
    } finally {
      setUpdating(false)
    }
  }

  // Opening the CV, the cover letter or the profile counts as having looked at this applicant.
  const markSeen = () => onSeen?.(application.id, application.is_new)

  const handleDownloadCv = async () => {
    markSeen()
    try {
      window.open(application.cv_url, '_blank', 'noopener,noreferrer')
    } catch {
      onError('Failed to open CV.')
    }
  }

  // Candidate name: backend may provide it directly or as separate first/last fields
  const candidateName = application.candidate_name
    ?? (application.candidate_first_name
      ? `${application.candidate_first_name} ${application.candidate_last_name ?? ''}`.trim()
      : null)
    ?? 'Candidate'

  return (
    <div className="rounded-lg border border-border bg-surface overflow-hidden">
      {/* Main row */}
      <div className="flex flex-wrap items-center gap-3 p-4">
        {/* Avatar */}
        <span className="w-10 h-10 rounded-full border border-border bg-background flex items-center justify-center flex-shrink-0" aria-hidden="true">
          <User size={16} className="text-text-muted" />
        </span>

        {/* Info */}
        <div className="flex-1 min-w-0">
          <p className="font-semibold text-text text-sm break-words">
            {candidateName}
            {application.is_new && <span className="ml-2 align-middle"><NewBadge /></span>}
            {application.also_in_pipeline && (
              <span className="ml-2 align-middle"><SamePersonBadge>Also in your pipeline</SamePersonBadge></span>
            )}
          </p>
          <div className="flex flex-wrap gap-x-3 gap-y-0.5 mt-0.5 text-xs text-text-muted">
            {application.location && <span>📍 {application.location}</span>}
            {application.years_of_experience != null && (
              <span>{application.years_of_experience} yr{application.years_of_experience !== 1 ? 's' : ''} exp</span>
            )}
            <span className="hidden sm:inline">Applied {formatDate(application.status_updated_at)}</span>
          </div>
        </div>

        {/* Controls. On a phone they take their own full-width rows, in this order:
            row 1: match score, status, interview-list icon; row 2: Move to, CV, View profile.
            The `order-*` classes set that order; `sm:order-none` puts them back in
            reading order on a wider screen, where nothing is hidden. The heart, the
            "Interview sent" tag and the cover letter are desktop only. */}
        <div className="flex flex-wrap items-center gap-2 w-full sm:w-auto sm:ml-auto">
          {savedCandidates && application.candidate_profile_id && (
            <div className="hidden sm:block">
              <SaveHeartButton
                saved={savedCandidates.isSaved({ candidateProfileId: application.candidate_profile_id })}
                onToggle={() => savedCandidates.toggle({ candidateProfileId: application.candidate_profile_id })}
              />
            </div>
          )}

          {interviewList && application.candidate_profile_id && (
            <div className="order-3 sm:order-none">
              <InterviewListButton
                onList={interviewList.isOnList({ candidateProfileId: application.candidate_profile_id })}
                onToggle={() => { markSeen(); interviewList.toggle({ candidateProfileId: application.candidate_profile_id }) }}
              />
            </div>
          )}

          <div className="order-2 sm:order-none">
            <StatusBadge status={status} />
          </div>

          {hasAiInterview && (
            <span className="hidden sm:inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-brand-blue/10 text-brand-blue flex-shrink-0">
              Interview sent
            </span>
          )}

          {/* AI score badge with popout reasoning panel */}
          <div className="order-1 sm:order-none">
            <AiScoreBadge
              score={application.ai_score}
              failure={application.ai_score_failure}
              onRescore={onRescore}
              fitSummary={application.ai_fit_summary}
              strengths={application.ai_strengths}
              weaknesses={application.ai_weaknesses}
              onOpen={markSeen}
            />
          </div>

          {/* Forces the actions onto their own row on a phone */}
          <div className="order-4 basis-full h-0 sm:hidden" aria-hidden="true" />

          {/* Status transition dropdown */}
          {!isTerminal && (
            <div className="relative flex-1 sm:flex-none order-5 sm:order-none">
              <select
                defaultValue=""
                disabled={updating}
                onChange={handleStatusChange}
                aria-label="Move application to next status"
                className="w-full sm:w-auto appearance-none rounded-md border border-border bg-background pl-3 pr-7 py-1.5 text-xs text-text focus:outline-none focus:ring-2 focus:ring-brand-blue disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer"
              >
                <option value="" disabled>Move to...</option>
                {nextStatuses.map((s) => (
                  <option key={s} value={s}>{STATUS_LABELS[s] ?? s}</option>
                ))}
              </select>
              <ChevronDown size={12} className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-text-muted" />
            </div>
          )}

          {/* CV download */}
          {application.cv_url && (
            <Button size="sm" variant="outline" onClick={handleDownloadCv} className="flex-shrink-0 order-6 sm:order-none">
              Download CV
            </Button>
          )}

          {/* Expand toggle for cover letter (desktop only) */}
          {application.cover_letter && (
            <button
              type="button"
              onClick={() => { markSeen(); setExpanded((v) => !v) }}
              className="hidden sm:inline flex-shrink-0 text-xs text-brand-blue hover:underline focus-visible:outline-none"
            >
              {expanded ? 'Hide letter' : 'Cover letter'}
            </button>
          )}

          {/* View profile */}
          {application.candidate_profile_id && (
            <button
              type="button"
              onClick={() => { markSeen(); setProfileOpen(true) }}
              className="flex-shrink-0 text-xs text-brand-blue hover:underline focus-visible:outline-none order-7 sm:order-none"
            >
              View profile
            </button>
          )}
        </div>
      </div>

      {/* Cover letter expansion */}
      {expanded && application.cover_letter && (
        <div className="border-t border-border px-4 py-3 bg-background">
          <p className="text-xs font-medium text-text-muted mb-1">Cover Letter</p>
          <p className="text-sm text-text whitespace-pre-wrap leading-relaxed">
            {application.cover_letter}
          </p>
        </div>
      )}

      {/* Candidate profile panel */}
      {profileOpen && (
        <CandidateProfilePanel
          profileId={application.candidate_profile_id}
          jobId={jobId}
          onClose={() => setProfileOpen(false)}
        />
      )}

      {showInvitePrompt && (
        <SendInterviewInvitePrompt
          candidateName={candidateName}
          jobId={jobId}
          candidateProfileId={application.candidate_profile_id}
          hasInterviewBrief={hasInterview(job)}
          interviewList={interviewList}
          onJobUpdated={onJobUpdated}
          onClose={() => setShowInvitePrompt(false)}
          onSent={() => setAiInviteSentOverride(true)}
        />
      )}
    </div>
  )
}

// ─── Skeleton ─────────────────────────────────────────────────────────────────

function SkeletonCard() {
  return (
    <div className="flex items-center gap-4 rounded-lg border border-border bg-surface p-4 animate-pulse">
      <div className="w-10 h-10 rounded-full bg-gray-200 flex-shrink-0" />
      <div className="flex-1 space-y-2">
        <div className="h-4 bg-gray-200 rounded w-1/3" />
        <div className="h-3 bg-gray-200 rounded w-1/2" />
      </div>
      <div className="h-5 bg-gray-200 rounded-full w-20" />
      <div className="h-7 bg-gray-200 rounded w-24" />
    </div>
  )
}

// ─── Talent Pool Profile Panel (Item 3) ──────────────────────────────────────

function TalentPoolProfilePanel({ profile, onClose, onRescore }) {
  const [rescoring, setRescoring] = useState(false)
  if (!profile) return null
  return (
    <div className="fixed inset-0 z-50 flex justify-end" onClick={onClose}>
      <div className="absolute inset-0 bg-black/40" aria-hidden="true" />
      <div
        className="relative w-full max-w-md bg-white h-full overflow-y-auto shadow-xl flex flex-col"
        onClick={e => e.stopPropagation()}
        role="dialog" aria-modal="true" aria-label="Talent pool profile"
      >
        <div className="flex items-center justify-between px-6 py-4 border-b border-border sticky top-0 bg-white z-10">
          <h2 className="font-semibold text-text">Talent Pool Profile</h2>
          <button onClick={onClose} className="p-1.5 rounded-md text-text-muted hover:text-text hover:bg-surface-muted transition-colors">
            <X size={18} />
          </button>
        </div>
        <div className="flex-1 px-6 py-5 space-y-6">
          {/* Identity */}
          <div className="flex items-center gap-4">
            <div className="w-14 h-14 rounded-full bg-brand-blue/10 flex items-center justify-center flex-shrink-0">
              <Users size={24} className="text-brand-blue" />
            </div>
            <div>
              <p className="font-semibold text-text text-base">
                {profile.candidate_name ?? profile.candidate_email ?? 'Unnamed Candidate'}
              </p>
              {profile.candidate_current_title && (
                <p className="text-sm text-text-muted mt-0.5">{profile.candidate_current_title}</p>
              )}
              {profile.candidate_email && (
                <p className="text-xs text-text-muted">{profile.candidate_email}</p>
              )}
            </div>
          </div>

          {/* AI Score */}
          {profile.ai_score != null && (
            <div className="rounded-xl border border-border p-4 space-y-3">
              <div className="flex items-center justify-between">
                <p className="text-xs font-semibold text-text-muted uppercase tracking-wide flex items-center gap-1.5">
                  <Brain size={12} /> Assessment
                </p>
                <span
                  className={cn('px-2.5 py-0.5 rounded-full text-xs font-bold border', matchScoreBand(profile.ai_score).className)}
                  title={`Raw score: ${profile.ai_score}/100`}
                >
                  {matchScoreBand(profile.ai_score).label}
                </span>
              </div>
              {profile.ai_fit_summary && (
                <p className="text-sm text-text leading-relaxed">{profile.ai_fit_summary}</p>
              )}
              {profile.ai_strengths?.length > 0 && (
                <div>
                  <p className="text-xs font-semibold text-green-700 uppercase tracking-wide mb-1">Strengths</p>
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
                  <p className="text-xs font-semibold text-amber-700 uppercase tracking-wide mb-1">Considerations</p>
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
          )}

          {/* Source info */}
          <div>
            <p className="text-xs font-semibold text-text-muted uppercase tracking-wide mb-2">Source</p>
            <div className="flex items-center gap-2 text-sm text-text">
              <span className="capitalize">{profile.source}</span>
              {profile.source_note && <span className="text-text-muted">({profile.source_note})</span>}
            </div>
          </div>

          {profile.ai_score == null && (
            <div className="rounded-lg bg-surface-muted border border-border px-4 py-3 text-sm text-text-muted text-center">
              {scoreFailureHelp(profile.ai_score_failure)
                ?? 'Scoring not yet computed. Attach this profile to a job and trigger scoring.'}
              {profile.ai_score_failure && onRescore && (
                <div className="mt-3">
                  <button
                    type="button"
                    disabled={rescoring}
                    onClick={async () => {
                      setRescoring(true)
                      try { await onRescore() } finally { setRescoring(false); onClose() }
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-brand-blue text-brand-blue hover:bg-brand-blue hover:text-white transition-colors disabled:opacity-50 cursor-pointer"
                  >
                    {rescoring ? 'Starting…' : 'Rescore this candidate'}
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

// ─── Pipeline Tab (Item 2) ────────────────────────────────────────────────────

function PipelineTab({
  profiles, loading, error, total, hasMore, filters, jobId,
  onProfileClick, onRefresh, onLoadMore, interviewList, onSeen,
  onlyNew = false, newCount = 0, onShowNew,
}) {
  const filtered = filters.isFiltered(true)
  const tabClass = (selected) => cn(
    'px-3 py-1.5 rounded-full text-xs font-medium transition-colors whitespace-nowrap flex-shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-blue',
    selected
      ? 'bg-brand-blue text-white'
      : 'bg-surface border border-border text-text-muted hover:text-text'
  )
  return (
    <div className="space-y-4">
      {/* All CVs, or only the ones not opened yet, with how many */}
      <div className="flex gap-1.5 overflow-x-auto pb-1" role="tablist" aria-label="Filter the pipeline by opened">
        <button
          type="button"
          role="tab"
          aria-selected={!onlyNew}
          onClick={() => onShowNew?.(false)}
          className={tabClass(!onlyNew)}
        >
          All
        </button>
        <NotOpenedTab selected={onlyNew} count={newCount} onClick={() => onShowNew?.(true)} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
        <p className="text-sm text-text-muted">
          External CVs uploaded and scored against this job.
        </p>
        <div className="flex items-center gap-2">
          <button onClick={onRefresh} className="text-xs text-brand-blue hover:underline">Refresh</button>
          <Link
            to={`/employer/talent-pool?job_id=${jobId}`}
            className="text-xs text-brand-blue hover:underline"
          >
            Manage in Talent Pool
          </Link>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <TalentPoolFilterControls filters={filters} hasJob />
        {total != null && (
          <span className="ml-auto text-xs text-text-muted">
            Showing {profiles.length} of {total}
          </span>
        )}
      </div>
      <MinScoreNote filters={filters} hasJob />

      {loading && profiles.length === 0 && (
        <div className="space-y-3">
          {[1, 2, 3].map(i => <div key={i} className="h-16 rounded-xl bg-white border border-border animate-pulse" />)}
        </div>
      )}

      {/* A failed load must never look like "no profiles". */}
      {!loading && error && (
        <div role="alert" className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 flex items-center justify-between">
          <span>{error}</span>
          <button onClick={onRefresh} className="text-xs font-semibold underline">Try again</button>
        </div>
      )}

      {!loading && !error && profiles.length === 0 && onlyNew && (
        <div className="text-center py-16 rounded-xl border border-dashed border-border bg-white">
          <Users size={28} className="mx-auto text-text-muted mb-3" />
          <p className="font-medium text-text text-sm mb-1">You have opened every CV</p>
          <p className="text-xs text-text-muted">New CVs will show here until you open them.</p>
        </div>
      )}

      {!loading && !error && profiles.length === 0 && !onlyNew && (
        <div className="text-center py-16 rounded-xl border border-dashed border-border bg-white">
          <Users size={28} className="mx-auto text-text-muted mb-3" />
          <p className="font-medium text-text text-sm mb-1">
            {filtered ? 'No pipeline profiles match these filters' : 'No pipeline profiles yet'}
          </p>
          <p className="text-xs text-text-muted mb-4">
            {filtered
              ? 'Try a wider date range or a lower minimum score.'
              : 'Upload CVs from the Talent Pool to score them against this job.'}
          </p>
          {filtered ? (
            <button
              onClick={filters.clear}
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-brand-blue border border-brand-blue/30 px-3 py-1.5 rounded-lg hover:bg-brand-blue/5 transition-colors"
            >
              Clear filters
            </button>
          ) : (
            <Link
              to={`/employer/talent-pool?job_id=${jobId}`}
              className="inline-flex items-center gap-1.5 text-xs font-semibold text-white bg-brand-blue px-3 py-1.5 rounded-lg hover:bg-brand-blue-dark transition-colors"
            >
              <Upload size={12} /> Upload CVs
            </Link>
          )}
        </div>
      )}

      {profiles.length > 0 && (
        <div className={cn('space-y-2 transition-opacity', loading && 'opacity-60')}>
          {profiles.map((p, i) => (
            <div
              key={p.id}
              className="w-full flex items-center gap-2 sm:gap-4 px-3 sm:px-4 py-3 rounded-xl border border-border bg-white hover:border-brand-blue/20 hover:shadow-sm transition-all group"
            >
              {/* On a phone the rank, avatar, status chip and brain icon are left out so the
                  candidate's name has room to be read */}
              <button
                type="button"
                onClick={() => { onSeen?.(p.id, p.is_new); onProfileClick(p) }}
                className="flex items-center gap-2 sm:gap-4 flex-1 min-w-0 text-left"
              >
                <span className="hidden sm:flex w-7 h-7 rounded-full bg-surface-muted text-text-muted text-xs font-semibold items-center justify-center flex-shrink-0">
                  {/* A rank only means something when sorted by score */}
                  {filters.sortBy === 'score' ? i + 1 : '·'}
                </span>
                <div className="hidden sm:flex w-9 h-9 rounded-full bg-brand-blue/10 items-center justify-center flex-shrink-0">
                  <Users size={15} className="text-brand-blue" />
                </div>
                <div className="flex-1 min-w-0">
                  <p className="flex items-center gap-2 text-sm font-semibold text-text">
                    <span className="truncate">{p.candidate_name ?? p.candidate_email ?? 'Unnamed Candidate'}</span>
                    {p.is_new && <NewBadge />}
                    {p.also_applied && <SamePersonBadge>Also applied for this job</SamePersonBadge>}
                  </p>
                  <p className="text-xs text-text-muted truncate">
                    {[p.candidate_current_title, p.candidate_email].filter(Boolean).join(' · ') || 'No details yet'}
                  </p>
                  <AgeLabel profile={p} />
                </div>
                <div
                  className={cn(
                    'px-2.5 py-1.5 rounded-full border text-xs font-bold flex-shrink-0 whitespace-nowrap',
                    matchScoreBand(p.ai_score, p.ai_score_failure).className
                  )}
                  title={p.ai_score != null ? `Raw score: ${p.ai_score}/100` : (scoreFailureHelp(p.ai_score_failure) ?? undefined)}
                >
                  {matchScoreBand(p.ai_score, p.ai_score_failure).label}
                </div>
                <span className="hidden sm:inline text-xs text-text-muted capitalize px-2.5 py-0.5 rounded-full border border-border">
                  {(p.status || '').replace('_', ' ')}
                </span>
                <Brain size={14} className="hidden sm:block text-text-muted group-hover:text-brand-blue transition-colors flex-shrink-0" />
              </button>

              {interviewList && (
                <InterviewListButton
                  onList={interviewList.isOnList({
                    talentPoolProfileId: p.id,
                    candidateProfileId: p.candidate_profile_id,
                  })}
                  onToggle={() => {
                    onSeen?.(p.id, p.is_new)
                    interviewList.toggle({
                      talentPoolProfileId: p.id,
                      candidateProfileId: p.candidate_profile_id,
                    })
                  }}
                />
              )}
            </div>
          ))}
        </div>
      )}

      {hasMore && (
        <div className="flex justify-center pt-2">
          <Button variant="outline" size="sm" onClick={onLoadMore} disabled={loading}>
            {loading ? 'Loading…' : 'Load more'}
          </Button>
        </div>
      )}
    </div>
  )
}

// ─── AI Talent Matches Tab ────────────────────────────────────────────────────

function AiMatchesSkeletonCard() {
  return (
    <div className="rounded-2xl border border-border bg-white p-5 animate-pulse space-y-4">
      <div className="flex items-start gap-4">
        <div className="w-11 h-11 rounded-full bg-gray-200 flex-shrink-0" />
        <div className="flex-1 space-y-2">
          <div className="h-4 bg-gray-200 rounded w-2/3" />
          <div className="h-3 bg-gray-200 rounded w-1/2" />
        </div>
        <div className="w-14 h-14 rounded-full bg-gray-200 flex-shrink-0" />
      </div>
      <div className="flex gap-1.5">
        <div className="h-5 w-14 bg-gray-200 rounded-full" />
        <div className="h-5 w-16 bg-gray-200 rounded-full" />
        <div className="h-5 w-12 bg-gray-200 rounded-full" />
      </div>
    </div>
  )
}

function AiMatchesTab({
  matches, loading, error, notReady, planRequired, onRefresh, onScored,
  jobId, creditsBalance, creditsLoading, onCreditSpent, onError, savedCandidates, interviewList,
}) {
  // Starter: AI matching is a Professional feature, so explain that instead of showing a
  // list or an error.
  if (planRequired) {
    return (
      <div className="text-center py-16 px-4 rounded-xl border border-dashed border-border bg-white">
        <Sparkles size={28} className="mx-auto text-brand-blue mb-3" />
        <p className="font-medium text-text text-sm mb-1">Talent Matches is part of the Professional plan</p>
        <p className="text-xs text-text-muted mb-4 max-w-sm mx-auto">
          Upgrade to see the talent pool candidates ranked by how well they fit this job.
        </p>
        <Link
          to="/pricing"
          className="inline-flex items-center gap-1.5 text-xs font-semibold text-white bg-brand-blue px-4 py-2 rounded-lg hover:bg-brand-blue-dark transition-colors"
        >
          See plans
        </Link>
      </div>
    )
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-text-muted flex items-center gap-1.5">
          <Sparkles size={14} className="text-brand-blue" />
          Talent pool candidates ranked by similarity to this job.
        </p>
        <div className="flex items-center gap-3">
          {!creditsLoading && creditsBalance != null && (
            <span
              title="Each introduction request costs 1 credit"
              className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-surface-muted border border-border text-xs font-semibold text-text"
            >
              <Coins size={13} className="text-brand-blue" />
              {creditsBalance} credit{creditsBalance !== 1 ? 's' : ''}
            </span>
          )}
          <Link to="/employer/introductions" className="text-xs text-brand-blue hover:underline">
            View all introductions
          </Link>
          <button type="button" onClick={onRefresh} className="text-xs text-brand-blue hover:underline">
            Refresh
          </button>
        </div>
      </div>

      {notReady && (
        <div className="text-center py-16 rounded-xl border border-dashed border-border bg-white">
          <Sparkles size={28} className="mx-auto text-text-muted mb-3" />
          <p className="font-medium text-text text-sm mb-1">Matches are being generated</p>
          <p className="text-xs text-text-muted">Check back shortly.</p>
        </div>
      )}

      {!notReady && error && (
        <p className="text-sm text-red-600" role="alert">{error}</p>
      )}

      {!notReady && loading && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          {Array.from({ length: 4 }).map((_, i) => <AiMatchesSkeletonCard key={i} />)}
        </div>
      )}

      {!notReady && !loading && !error && matches.length === 0 && (
        <div className="text-center py-16 rounded-xl border border-dashed border-border bg-white">
          <Users size={28} className="mx-auto text-text-muted mb-3" />
          <p className="font-medium text-text text-sm mb-1">No matches found</p>
          <p className="text-xs text-text-muted">
            No consenting talent pool profiles are similar enough to this job yet.
          </p>
        </div>
      )}

      {!notReady && !loading && matches.length > 0 && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          {matches.map((m) => (
            <TalentMatchCard
              key={m.profile_id}
              match={m}
              jobId={jobId}
              hasCredits={(creditsBalance ?? 0) > 0}
              onCreditSpent={onCreditSpent}
              onError={onError}
              savedCandidates={savedCandidates}
              interviewList={interviewList}
              onScored={onScored}
            />
          ))}
        </div>
      )}
    </div>
  )
}

// ─── Interview List Tab ───────────────────────────────────────────────────────

// Maps the real Interview.status (or null = never invited) to button label + badge.
const INTERVIEW_STATUS_META = {
  PENDING: { button: 'Resend', badge: 'Sent: awaiting response', badgeClass: 'text-amber-600' },
  // `restart`: a candidate who is stuck (frozen screen, lost connection) can be given a fresh
  // interview on a new link from the row itself, once they have been quiet for ten minutes.
  IN_PROGRESS: { button: 'Resend', restart: true, badge: 'In progress', badgeClass: 'text-blue-600' },
  UPLOADED: { button: null, badge: 'Completed', badgeClass: 'text-green-600' },
  SCORED: { button: null, retake: true, badge: 'Completed', badgeClass: 'text-green-600' },
  EXPIRED: { button: 'Resend', badge: 'Link expired', badgeClass: 'text-red-600' },
  // Older servers do not say why a FAILED interview failed, so this is the fallback.
  FAILED: { button: 'Resend', badge: 'Scoring failed', badgeClass: 'text-red-600' },
  // A strict interview that ended early: no Resend (the link would only show the candidate that
  // it ended). The employer reviews it and can reinstate it from the review window.
  ENDED_CONDUCT: { button: null, reviewLabel: 'Review and reinstate', badge: 'Ended early', badgeClass: 'text-amber-600' },
  STOPPED: { button: null, reviewLabel: 'Review and reinstate', badge: 'Stopped by the candidate', badgeClass: 'text-amber-600' },
}

// A FAILED interview failed for one of two reasons, and the server says which. The recording
// never arriving is recovered with Reopen or Start over; a scoring failure is reviewed (the
// recording and the transcript are there), and a resend could not help.
const NEVER_FINISHED_META = {
  button: null,
  recover: true,
  badge: 'Recording not received',
  badgeClass: 'text-red-600',
}
const SCORING_FAILED_META = {
  button: null,
  retry: true,
  retake: true,
  reviewLabel: 'Review interview',
  badge: 'Scoring failed',
  badgeClass: 'text-red-600',
}
// Shown after "Retry scoring" is pressed, until the page is next loaded.
const SCORING_AGAIN_META = {
  button: null,
  reviewLabel: 'Review interview',
  badge: 'Scoring again. Check back in a minute.',
  badgeClass: 'text-blue-600',
}

function interviewMeta(status, failure) {
  if (status === 'SCORING') return SCORING_AGAIN_META
  if (status === 'FAILED' && failure === 'NEVER_FINISHED') return NEVER_FINISHED_META
  if (status === 'FAILED' && failure === 'SCORING_FAILED') return SCORING_FAILED_META
  return status ? INTERVIEW_STATUS_META[status] : null
}

function InterviewListRow({ item, jobId, hasInterviewBrief, onRemoved, onInvited }) {
  const [showPanel, setShowPanel] = useState(false)
  const [showCvModal, setShowCvModal] = useState(false)
  const [showActionModal, setShowActionModal] = useState(false)
  const [showInterviewDetail, setShowInterviewDetail] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [sending, setSending] = useState(false)
  const [sendError, setSendError] = useState(null)
  const [statusOverride, setStatusOverride] = useState(null)
  const [emailInput, setEmailInput] = useState('')
  const [savingEmail, setSavingEmail] = useState(false)
  const [copyingLink, setCopyingLink] = useState(false)
  const [linkCopied, setLinkCopied] = useState(false)
  // Shown when the browser refuses clipboard access, so the link can be copied by hand.
  const [manualLink, setManualLink] = useState(null)

  const isSelfRegistered = item.ownership === 'self_registered' && item.candidate_profile_id
  const canViewCv = item.has_cv_access
  const interviewStatus = statusOverride ?? item.interview_status ?? null
  const statusMeta = interviewMeta(interviewStatus, statusOverride ? null : item.interview_failure)
  // The name shown: the one on the list, until it is corrected here.
  const [shownName, setShownName] = useState({
    candidate_name: item.candidate_name ?? null,
    name_overridden: Boolean(item.name_overridden),
  })
  const [recovering, setRecovering] = useState(false)
  const [retrying, setRetrying] = useState(false)
  const [confirmStartOver, setConfirmStartOver] = useState(false)
  const [recoverNote, setRecoverNote] = useState(null)
  const needsEmail = sendError === 'No email on file for this candidate'

  const handleViewClick = () => {
    if (isSelfRegistered) return setShowPanel(true)
    if (canViewCv) return setShowCvModal(true)
    setShowActionModal(true)
  }

  const handleRemove = async () => {
    if (removing) return
    setRemoving(true)
    try {
      await api.delete('/api/v1/interview-list', {
        params: { job_id: jobId, talent_pool_profile_id: item.talent_pool_profile_id },
      })
      onRemoved(item.id)
    } finally {
      setRemoving(false)
    }
  }

  const handleSendInvite = async () => {
    if (sending) return
    setSending(true)
    setSendError(null)
    try {
      const { data } = await api.post(
        `/api/v1/interviews/${item.talent_pool_profile_id}/send-invite`,
        null,
        { params: { job_id: jobId } }
      )
      if (data.sent) {
        setStatusOverride('PENDING')
        onInvited?.()
      } else {
        setSendError(data.reason)
      }
    } catch (err) {
      setSendError(interviewUnavailableMessage(err) ?? 'Something went wrong')
    } finally {
      setSending(false)
    }
  }

  // Scores an interview again after scoring failed: the recording and the transcript are kept, so
  // the candidate does nothing. The credits given back when it failed are taken again.
  const handleRetryScoring = async () => {
    if (retrying) return
    setRetrying(true)
    setSendError(null)
    try {
      await api.post('/api/v1/interviews/score', null, {
        params: { job_id: jobId, talent_pool_profile_id: item.talent_pool_profile_id },
      })
      setStatusOverride('SCORING')
      onInvited?.()
    } catch (err) {
      const message = err.response?.data?.message
      setSendError(
        err.response
          ? (typeof message === 'string' ? message : 'Something went wrong')
          : 'We could not reach the server. Check your connection and try again.'
      )
    } finally {
      setRetrying(false)
    }
  }

  // Lets a candidate who completed the interview take it again (for example after a low score).
  // It replaces the first attempt, so it asks first, and it takes the interview's credits again.
  const handleRetakeCompleted = () => {
    if (
      !window.confirm(
        'The candidate will take the interview again from the start. This deletes the first attempt’s score, answers and recording, uses the interview’s credits again, and emails them a fresh link. It cannot be undone. Continue?'
      )
    ) {
      return
    }
    handleRecover(true)
  }

  // Recovers an interview whose recording never arrived: reopen it so the candidate can send the
  // recording their browser kept, or start it over. If the recording turns out to be in storage,
  // the server just completes it.
  const handleRecover = async (startOver) => {
    if (recovering) return
    setRecovering(true)
    setSendError(null)
    setRecoverNote(null)
    setConfirmStartOver(false)
    try {
      const { data } = await api.post(
        `/api/v1/interviews/${item.talent_pool_profile_id}/recover`,
        null,
        { params: { job_id: jobId, start_over: startOver } }
      )
      if (data.outcome === 'completed') {
        setStatusOverride('UPLOADED')
        setRecoverNote('The recording was found. It is being scored.')
      } else {
        setStatusOverride('PENDING')
        if (data.email_sent) {
          setRecoverNote('The candidate was sent their link again.')
        } else {
          setRecoverNote('There is no email on file. Send them this link:')
          setManualLink(data.interview_url)
        }
      }
      onInvited?.()
    } catch (err) {
      const message = err.response?.data?.message
      setSendError(
        err.response
          ? (typeof message === 'string' ? message : 'Something went wrong')
          : 'We could not reach the server. Check your connection and try again.'
      )
    } finally {
      setRecovering(false)
    }
  }

  // Gets the candidate's interview link without emailing it, so it can be shared
  // another way (WhatsApp, a different email). A link already in use is returned
  // unchanged by the server, so clicking this never breaks a candidate's session.
  const handleCopyLink = async () => {
    if (copyingLink) return
    setCopyingLink(true)
    setSendError(null)
    setLinkCopied(false)
    setManualLink(null)
    try {
      const { data } = await api.post(
        `/api/v1/interviews/${item.talent_pool_profile_id}/interview-link`,
        null,
        { params: { job_id: jobId } }
      )
      onInvited?.()
      try {
        await navigator.clipboard.writeText(data.interview_url)
        setLinkCopied(true)
        setTimeout(() => setLinkCopied(false), 4000)
      } catch {
        setManualLink(data.interview_url)
      }
    } catch (err) {
      const body = err.response?.data
      const msg = body?.message ?? body?.detail
      setSendError(
        interviewUnavailableMessage(err) ?? (typeof msg === 'string' ? msg : 'Could not get the link')
      )
    } finally {
      setCopyingLink(false)
    }
  }

  const handleSaveEmailAndSend = async () => {
    if (!emailInput.trim() || savingEmail) return
    setSavingEmail(true)
    try {
      await api.patch(`/api/v1/talent-pool/${item.talent_pool_profile_id}/email`, {
        email: emailInput.trim(),
      })
      await handleSendInvite()
    } catch (err) {
      const body = err.response?.data
      const msg = body?.message ?? body?.detail
      setSendError(typeof msg === 'string' ? msg : 'Failed to save email')
    } finally {
      setSavingEmail(false)
    }
  }

  return (
    <div className="rounded-xl border border-border bg-white p-4 flex flex-wrap items-center gap-3 sm:gap-4">
      {/* The name block takes the whole first line on a phone, with the buttons below it */}
      <div className="flex items-center gap-3 w-full sm:w-auto sm:flex-1 min-w-0">
        <span className="w-10 h-10 rounded-full bg-brand-blue/10 flex items-center justify-center flex-shrink-0">
          <User size={16} className="text-brand-blue" />
        </span>

        <div className="flex-1 min-w-0">
          {/* A CV's name is often misread, so the person who sourced it can correct it */}
          {item.ownership === 'own_sourced' && !item.email_only ? (
            <div className="font-semibold text-text text-sm break-words">
              <CandidateNameEditor
                profileId={item.talent_pool_profile_id}
                name={shownName.candidate_name}
                overridden={shownName.name_overridden}
                onSaved={setShownName}
                fallback="Private profile"
              />
            </div>
          ) : (
            <p className="font-semibold text-text text-sm break-words sm:truncate">{item.candidate_name ?? 'Private profile'}</p>
          )}
          <div className="flex flex-wrap gap-x-3 gap-y-0.5 mt-0.5 text-xs text-text-muted">
            {item.current_title && <span>{item.current_title}</span>}
            {item.location && <span>{item.location}</span>}
            {item.years_of_experience != null && <span>{item.years_of_experience} yrs exp</span>}
          </div>
          {item.note && <p className="text-xs text-text-muted italic mt-1">"{item.note}"</p>}
        </div>
      </div>

      {/* An email typed in to send the interview to has no CV or profile to open. */}
      {!item.email_only && (
        <button
          type="button"
          onClick={handleViewClick}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-border text-text hover:bg-surface-muted transition-colors flex-shrink-0"
        >
          {isSelfRegistered
            ? <><Eye size={13} /> View Profile</>
            : canViewCv
              ? <><FileText size={13} /> View CV</>
              : <><FileText size={13} /> Request Introduction</>}
        </button>
      )}

      <InterviewListButton onList onToggle={handleRemove} className={removing ? 'opacity-50' : ''} />

      {hasInterviewBrief && (statusMeta?.button !== null) && (
        <div className="flex flex-col items-end gap-1 flex-shrink-0">
          <button
            type="button"
            onClick={handleSendInvite}
            disabled={sending}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-brand-blue text-brand-blue hover:bg-brand-blue/5 transition-colors disabled:opacity-50"
          >
            <Send size={13} />
            {sending ? 'Sending…' : (statusMeta?.button ?? 'Send interview link')}
          </button>
          <button
            type="button"
            onClick={handleCopyLink}
            disabled={copyingLink}
            className="inline-flex items-center gap-1 text-[11px] font-medium text-text-muted hover:text-brand-blue transition-colors disabled:opacity-50"
          >
            {linkCopied ? <CheckIcon size={11} /> : <Copy size={11} />}
            {copyingLink ? 'Getting link…' : linkCopied ? 'Link copied' : 'Copy link'}
          </button>
          {statusMeta?.restart && !confirmStartOver && (
            <button
              type="button"
              onClick={() => setConfirmStartOver(true)}
              disabled={recovering}
              className="text-[11px] font-medium text-text-muted hover:text-brand-blue transition-colors disabled:opacity-50"
            >
              Create a new interview link
            </button>
          )}
          {statusMeta?.restart && confirmStartOver && (
            <div role="alert" className="max-w-[16rem] rounded-lg border border-amber-200 bg-amber-50 p-2 text-[11px] text-amber-900 space-y-1.5">
              <p>
                Only do this if the candidate is stuck (a frozen screen or a lost connection). It deletes
                the answers and recording so far, gives them a fresh interview with the full time on a new
                link, and emails it to them. The old link stops working. Nothing is charged again. If they
                were active in the last ten minutes this is refused.
              </p>
              <div className="flex justify-end gap-2">
                <button type="button" onClick={() => setConfirmStartOver(false)} className="font-medium text-text-muted hover:text-text">
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => handleRecover(true)}
                  disabled={recovering}
                  className="font-semibold text-red-700 hover:underline disabled:opacity-50"
                >
                  {recovering ? 'Working…' : 'Delete and send a new link'}
                </button>
              </div>
            </div>
          )}
          {manualLink && (
            <input
              readOnly
              value={manualLink}
              onFocus={(e) => e.target.select()}
              aria-label="Interview link"
              className="w-56 text-[11px] rounded border border-border px-2 py-1"
            />
          )}
          {statusMeta && (
            <span className={cn('text-[11px]', statusMeta.badgeClass)}>{statusMeta.badge}</span>
          )}
          {sendError && (
            <span className="text-[11px] text-red-600">Failed: {sendError}</span>
          )}
        </div>
      )}
      {hasInterviewBrief && statusMeta?.recover && (
        <div className="flex flex-col items-end gap-1 flex-shrink-0 max-w-[16rem]">
          <button
            type="button"
            onClick={() => handleRecover(false)}
            disabled={recovering}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-brand-blue text-brand-blue hover:bg-brand-blue/5 transition-colors disabled:opacity-50"
          >
            <Send size={13} />
            {recovering ? 'Working…' : 'Reopen for the candidate'}
          </button>
          {!confirmStartOver && (
            <button
              type="button"
              onClick={() => setConfirmStartOver(true)}
              disabled={recovering}
              className="text-[11px] font-medium text-text-muted hover:text-brand-blue transition-colors disabled:opacity-50"
            >
              Start over instead
            </button>
          )}
          {confirmStartOver && (
            <div role="alert" className="rounded-lg border border-amber-200 bg-amber-50 p-2 text-[11px] text-amber-900 space-y-1.5">
              <p>
                This deletes the answers from the unfinished interview and gives the candidate a fresh
                one with the full time. Only do it if they cannot send the first recording.
              </p>
              <div className="flex justify-end gap-2">
                <button type="button" onClick={() => setConfirmStartOver(false)} className="font-medium text-text-muted hover:text-text">
                  Cancel
                </button>
                <button type="button" onClick={() => handleRecover(true)} className="font-semibold text-red-700 hover:underline">
                  Delete and start over
                </button>
              </div>
            </div>
          )}
          <span className={cn('text-[11px]', statusMeta.badgeClass)}>{statusMeta.badge}</span>
          <span className="text-[11px] text-text-muted text-right">
            The candidate finished answering but the recording did not arrive. Reopening works if their
            browser still has it. If this interview&apos;s credit was given back, either choice uses one again.
          </span>
          {sendError && <span className="text-[11px] text-red-600">Failed: {sendError}</span>}
        </div>
      )}
      {recoverNote && (
        // The link itself, when there is no email to send it to, is the box under "Copy link".
        <div className="w-full text-xs text-text-muted" role="status">{recoverNote}</div>
      )}
      {hasInterviewBrief && statusMeta?.button === null && !statusMeta?.recover && (
        <div className="flex flex-col items-end gap-1 flex-shrink-0">
          <button
            type="button"
            onClick={() => setShowInterviewDetail(true)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-brand-blue text-brand-blue hover:bg-brand-blue/5 transition-colors"
          >
            <PlayCircle size={13} /> {statusMeta.reviewLabel ?? 'Review interview'}
          </button>
          {statusMeta.retry && (
            <button
              type="button"
              onClick={handleRetryScoring}
              disabled={retrying}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-brand-blue text-white hover:bg-brand-blue/90 transition-colors disabled:opacity-50"
            >
              <Sparkles size={13} /> {retrying ? 'Starting…' : 'Retry scoring'}
            </button>
          )}
          <span className={cn('text-[11px]', statusMeta.badgeClass)}>{statusMeta.badge}</span>
          {statusMeta.retry && (
            <span className="text-[11px] text-text-muted text-right max-w-[16rem]">
              The recording arrived but scoring did not finish. If its credit was given back, retrying uses one again.
            </span>
          )}
          {/* A completed interview can be taken again, for example after a low score */}
          {statusMeta.retake && (
            <button
              type="button"
              onClick={handleRetakeCompleted}
              disabled={recovering}
              className="text-[11px] font-medium text-text-muted hover:text-brand-blue transition-colors disabled:opacity-50"
            >
              {recovering ? 'Working…' : 'Let them take it again'}
            </button>
          )}
          {sendError && (statusMeta.reviewLabel || statusMeta.retake) && (
            <span className="text-[11px] text-red-600">Failed: {sendError}</span>
          )}
        </div>
      )}

      {needsEmail && (
        <div className="w-full flex items-center gap-2 pt-1 border-t border-border">
          <input
            type="email"
            value={emailInput}
            onChange={(e) => setEmailInput(e.target.value)}
            placeholder="Enter candidate's email to send"
            className="flex-1 text-sm rounded-lg border border-border px-3 py-1.5 focus:outline-none focus:ring-2 focus:ring-brand-blue/40"
          />
          <button
            type="button"
            onClick={handleSaveEmailAndSend}
            disabled={savingEmail || sending || !emailInput.trim()}
            className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-brand-blue text-white hover:bg-brand-blue/90 transition-colors disabled:opacity-50 flex-shrink-0"
          >
            {savingEmail || sending ? 'Sending…' : 'Save & send'}
          </button>
        </div>
      )}

      {showPanel && (
        <CandidateProfilePanel profileId={item.candidate_profile_id} onClose={() => setShowPanel(false)} />
      )}
      {showCvModal && (
        <SourcedCvModal
          profileId={item.talent_pool_profile_id}
          jobId={jobId}
          hasInterviewBrief={hasInterviewBrief}
          onSent={() => setStatusOverride('PENDING')}
          onClose={() => setShowCvModal(false)}
        />
      )}
      {showActionModal && (
        <CandidateActionModal
          match={{
            id: item.talent_pool_profile_id,
            ownership: item.ownership,
            candidate_name: item.candidate_name,
            current_title: item.current_title,
          }}
          onClose={() => setShowActionModal(false)}
        />
      )}
      {showInterviewDetail && (
        <InterviewDetailModal
          jobId={jobId}
          talentPoolProfileId={item.talent_pool_profile_id}
          candidateName={item.candidate_name}
          // Reinstated: the candidate has the interview again, so the row is back to "sent".
          onReinstated={() => setStatusOverride('PENDING')}
          onClose={() => setShowInterviewDetail(false)}
        />
      )}
    </div>
  )
}

// A job has an interview to invite people to when it has a written brief or saved questions: the
// strict interview works from its questions alone, so the brief is optional.
const hasInterview = (job) => !!job?.interview_brief || !!job?.has_interview_questions

function InterviewListTab({ jobId, job, onJobUpdated }) {
  useReportStep('interview_list')
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [sendingAll, setSendingAll] = useState(false)
  const [bulkSummary, setBulkSummary] = useState(null)
  const [showBriefModal, setShowBriefModal] = useState(false)
  const [showQuestionsModal, setShowQuestionsModal] = useState(false)
  const [showProfileModal, setShowProfileModal] = useState(false)
  // What an interview costs and the balance, shown before anything is sent and
  // refreshed after each send (a send takes credits).
  const [pricing, setPricing] = useState(null)

  const hasInterviewBrief = hasInterview(job)

  const loadPricing = useCallback(() => {
    api.get('/api/v1/interviews/pricing')
      .then(({ data }) => setPricing(data))
      .catch(() => setPricing(null))
  }, [])

  useEffect(() => { loadPricing() }, [loadPricing])

  const load = useCallback(() => {
    setLoading(true)
    api.get('/api/v1/interview-list', { params: { job_id: jobId } })
      .then(({ data }) => setItems(data.items ?? []))
      .catch(() => setItems([]))
      .finally(() => setLoading(false))
  }, [jobId])

  useEffect(() => { load() }, [load])

  const handleRemoved = (entryId) => {
    setItems((prev) => prev.filter((i) => i.id !== entryId))
  }

  const handleSendAll = async () => {
    if (sendingAll) return
    setSendingAll(true)
    setBulkSummary(null)
    try {
      const { data } = await api.post('/api/v1/interviews/send-invites', null, {
        params: { job_id: jobId },
      })
      const skippedCount = data.skipped?.length ?? 0
      // Many candidates are often skipped for the same reason (e.g. the daily
      // limit), so list each distinct reason once.
      const reasons = [...new Set((data.skipped ?? []).map((s) => s.reason))]
      setBulkSummary(
        skippedCount > 0
          ? `Sent to ${data.sent}, skipped ${skippedCount} (${reasons.join(', ')})`
          : `Sent to ${data.sent}`
      )
      load()
      loadPricing()
    } catch (err) {
      setBulkSummary(interviewUnavailableMessage(err) ?? 'Failed to send invites. Please try again.')
    } finally {
      setSendingAll(false)
    }
  }

  if (loading) {
    return (
      <div className="space-y-3">
        {[1, 2, 3].map((i) => <div key={i} className="h-16 rounded-xl bg-white border border-border animate-pulse" />)}
      </div>
    )
  }

  // Shown whether or not anyone is on the list yet, so the brief can be changed
  // before the first invite goes out.
  const editBriefButton = hasInterviewBrief && (
    <button
      type="button"
      onClick={() => setShowBriefModal(true)}
      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-border text-text hover:bg-surface-muted transition-colors"
    >
      <Pencil size={13} />
      Edit interview brief
    </button>
  )

  const briefModal = showBriefModal && (
    <InterviewBriefSetupModal
      jobId={jobId}
      initialBrief={job?.interview_brief ?? ''}
      onClose={() => setShowBriefModal(false)}
      onSaved={(updatedJob) => {
        onJobUpdated?.(updatedJob)
        setShowBriefModal(false)
      }}
    />
  )

  // The strict interview shows each candidate the same list of questions. Only offered when the
  // platform's interview style is "strict"; with the live interview there are no questions to edit.
  // The scoring profile (competencies with weights) sits beside it, for the same reason.
  const questionsButton = pricing?.style === 'strict' && (
    <>
      <button
        type="button"
        onClick={() => setShowQuestionsModal(true)}
        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-border text-text hover:bg-surface-muted transition-colors"
      >
        <ListOrdered size={13} />
        Interview questions
      </button>
      <button
        type="button"
        onClick={() => setShowProfileModal(true)}
        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold border border-border text-text hover:bg-surface-muted transition-colors"
      >
        <Scale size={13} />
        Scoring profile
      </button>
    </>
  )

  const questionsModal = (
    <>
      {showQuestionsModal && (
        <InterviewQuestionsModal
          jobId={jobId}
          hasBrief={!!job?.interview_brief}
          onSaved={(data) => onJobUpdated?.({ ...job, has_interview_questions: (data?.questions?.length ?? 0) > 0 })}
          onClose={() => setShowQuestionsModal(false)}
        />
      )}
      {showProfileModal && (
        <ScoringProfileModal jobId={jobId} onClose={() => setShowProfileModal(false)} />
      )}
    </>
  )

  // Send the interview to an email address with no CV. Only once the interview is set up, since
  // there is nothing to send before; the address then appears in the list below.
  const inviteByEmail = hasInterviewBrief && (
    <InviteByEmailForm
      jobId={jobId}
      onInvited={() => {
        load()
        loadPricing()
      }}
    />
  )

  if (items.length === 0) {
    return (
      <div className="space-y-3">
        {(editBriefButton || questionsButton) && (
          <div className="flex flex-wrap justify-end gap-2">{editBriefButton}{questionsButton}</div>
        )}
        {inviteByEmail}
        {briefModal}
        {questionsModal}
        <div className="text-center py-16 rounded-xl border border-dashed border-border bg-white">
          <CalendarCheck size={28} className="mx-auto text-text-muted mb-3" />
          <p className="font-medium text-text text-sm mb-1">No one on the interview list yet</p>
          <p className="text-xs text-text-muted">
            Add candidates from Applicants, Talent Pipeline, or Talent Matches above
            {hasInterviewBrief ? ', or send the interview to an email address.' : '.'}
          </p>
        </div>
      </div>
    )
  }

  const pricingNote = interviewPricingNote(pricing)

  return (
    <div className="space-y-3">
      <ShareInterviewResults jobId={jobId} />
      {hasInterviewBrief && <ScoreVisibilityToggle jobId={jobId} />}
      {pricingNote && (
        <p className={cn('text-xs', pricingNote.short ? 'text-red-600' : 'text-text-muted')}>
          {pricingNote.text}{' '}
          {pricingNote.short && (
            <Link to="/employer/billing" className="font-medium underline">Buy credits</Link>
          )}
        </p>
      )}
      {hasInterviewBrief ? (
        <div className="flex flex-col items-end gap-1">
          <div className="flex flex-wrap justify-end gap-2">
            {editBriefButton}
            {questionsButton}
            <button
              type="button"
              onClick={handleSendAll}
              disabled={sendingAll}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-brand-blue text-white hover:bg-brand-blue/90 transition-colors disabled:opacity-50"
            >
              <Send size={13} />
              {sendingAll ? 'Sending…' : 'Send interview link to all'}
            </button>
          </div>
          {bulkSummary && <span className="text-[11px] text-text-muted">{bulkSummary}</span>}
        </div>
      ) : (
        <div className="flex flex-wrap justify-end gap-2">
          {questionsButton}
          <button
            type="button"
            onClick={() => setShowBriefModal(true)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold bg-brand-blue text-white hover:bg-brand-blue/90 transition-colors"
          >
            Set up interview →
          </button>
        </div>
      )}
      {inviteByEmail}
      {briefModal}
      {questionsModal}
      {items.map((item) => (
        <InterviewListRow
          key={item.id}
          item={item}
          jobId={jobId}
          hasInterviewBrief={hasInterviewBrief}
          onRemoved={handleRemoved}
          onInvited={loadPricing}
        />
      ))}
    </div>
  )
}

// ─── ApplicantsPage ───────────────────────────────────────────────────────────

const MAIN_TAB_KEYS = ['applicants', 'pipeline', 'ai-matches', 'interview-list']

export default function ApplicantsPage() {
  const { jobId } = useParams()
  const [searchParams] = useSearchParams()

  const [jobTitle, setJobTitle] = useState(null)
  const [job, setJob] = useState(null)
  const [activeTab, setActiveTab] = useState('all')
  const [applicants, setApplicants] = useState([])
  const [sortBy, setSortBy] = useState('ai_score')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [toast, setToast] = useState(null)
  const [cursor, setCursor] = useState(null)
  const [hasMore, setHasMore] = useState(false)
  const [shareOpen, setShareOpen] = useState(false)
  // Pipeline tab - talent pool profiles sourced for this job
  const [mainTab, setMainTab] = useState(() => {
    const t = searchParams.get('tab')
    return MAIN_TAB_KEYS.includes(t) ? t : 'applicants'
  }) // 'applicants' | 'pipeline' | 'ai-matches' | 'interview-list'
  const [pipeline, setPipeline] = useState([])
  const [pipelineLoading, setPipelineLoading] = useState(false)
  const [pipelineError, setPipelineError] = useState(null)
  const [pipelineCursor, setPipelineCursor] = useState(null)
  const [pipelineTotal, setPipelineTotal] = useState(null)
  // CVs sourced for this job that the employer has not opened, and whether the tab shows only those
  const [pipelineNewCount, setPipelineNewCount] = useState(0)
  const [pipelineOnlyNew, setPipelineOnlyNew] = useState(false)
  const pipelineFilters = useTalentPoolFilters()
  const { toParams: pipelineParams } = pipelineFilters
  const [selectedProfile, setSelectedProfile] = useState(null) // for detail panel

  // AI Talent Matches tab
  const {
    matches: aiMatches,
    loading: aiMatchesLoading,
    error: aiMatchesError,
    notReady: aiMatchesNotReady,
    planRequired: aiMatchesPlanRequired,
    fetchTalentMatches,
  } = useTalentMatches(jobId)
  const { balance: creditsBalance, loading: creditsLoading, refetch: refetchCredits } = useCredits()
  const savedCandidates = useSavedCandidates()
  const interviewList = useInterviewList(jobId)

  // New match count - fetched on load to power the badge on the tab
  const [newMatchCount, setNewMatchCount] = useState(0)
  useEffect(() => {
    api.get(`/api/v1/talent-pool/matches/${jobId}/new-count`)
      .then(({ data }) => setNewMatchCount(data.new_count ?? 0))
      .catch(() => {})
  }, [jobId])

  // Applicants who applied since the employer first used the markers and have not been opened,
  // and whether the list shows only those.
  const [newApplicantCount, setNewApplicantCount] = useState(0)
  const [onlyNew, setOnlyNew] = useState(false)
  const loadNewApplicantCount = useCallback(() => {
    api.get(`/api/v1/applications/job/${jobId}/new-count`)
      .then(({ data }) => setNewApplicantCount(data.count ?? 0))
      .catch(() => {})
  }, [jobId])
  useEffect(() => { loadNewApplicantCount() }, [loadNewApplicantCount])

  const showToast = useCallback((msg) => {
    setToast(msg)
    // Longer for a plan/limit error — needs enough time to read and click
    // the Upgrade link before it disappears.
    setTimeout(() => setToast(null), isPlanLimitMessage(msg) ? 8000 : 4000)
  }, [])

  const fetchApplicants = useCallback(async (status, nextCursor, replace) => {
    setLoading(true)
    setError(null)
    try {
      const params = { limit: 20 }
      if (status !== 'all') params.status = status
      if (nextCursor) params.cursor = nextCursor
      // Pass sort=ai_score to backend when that sort is active
      if (sortBy === 'ai_score') params.sort = 'ai_score'
      if (onlyNew) params.unseen = true

      const { data } = await api.get(`/api/v1/applications/job/${jobId}`, { params })
      const items = data.items ?? data
      const next = data.next_cursor ?? null

      // Grab job title from first result if available
      if (replace && items.length > 0 && items[0].job_title) {
        setJobTitle(items[0].job_title)
      }

      setApplicants((prev) => replace ? items : [...prev, ...items])
      setCursor(next)
      setHasMore(!!next)
    } catch {
      setError('Failed to load applicants. Please try again.')
    } finally {
      setLoading(false)
    }
  }, [jobId, onlyNew])

  // The employer opened an applicant (CV, cover letter or profile): it stops being new. The screen
  // updates at once and the server is told in the background (a failure only means it shows as
  // new again later). `wasNew` is what the row on screen showed when it was opened.
  const handleApplicantSeen = useCallback((applicationId, wasNew) => {
    if (!wasNew) return
    setApplicants((prev) => prev.map((a) => (a.id === applicationId ? { ...a, is_new: false } : a)))
    setNewApplicantCount((count) => Math.max(0, count - 1))
    api.post(`/api/v1/applications/${applicationId}/seen`).catch(() => loadNewApplicantCount())
  }, [loadNewApplicantCount])

  const loadPipelineNewCount = useCallback(() => {
    api.get('/api/v1/talent-pool/new-count', { params: { job_id: jobId } })
      .then(({ data }) => setPipelineNewCount(data.count ?? 0))
      .catch(() => {})
  }, [jobId])
  useEffect(() => { loadPipelineNewCount() }, [loadPipelineNewCount])

  const handlePipelineSeen = useCallback((profileId, wasNew) => {
    if (!wasNew) return
    setPipeline((prev) => prev.map((p) => (p.id === profileId ? { ...p, is_new: false } : p)))
    setPipelineNewCount((count) => Math.max(0, count - 1))
    api.post(`/api/v1/talent-pool/${profileId}/seen`).catch(() => loadPipelineNewCount())
  }, [loadPipelineNewCount])

  // Fetch job title as fallback when there are no applicants yet
  useEffect(() => {
    if (jobTitle) return
    api.get(`/api/v1/jobs/${jobId}`)
      .then(({ data }) => setJobTitle(data.title))
      .catch(() => {})
  }, [jobId, jobTitle])

  // Fetch the full job (needed for interview_brief, to gate the send-invite buttons)
  useEffect(() => {
    api.get(`/api/v1/jobs/${jobId}`)
      .then(({ data }) => setJob(data))
      .catch(() => {})
  }, [jobId])

  useEffect(() => {
    fetchApplicants(activeTab, null, true)
  }, [activeTab, sortBy, fetchApplicants])

  // Pages through the pipeline (50 at a time). The old single fetch capped the
  // tab at 100 profiles sorted by score, so on a big pool the newest,
  // lower-scoring CVs were silently never shown.
  const loadPipeline = useCallback(async (reset = true, cursor = null) => {
    setPipelineLoading(true)
    setPipelineError(null)
    try {
      const params = { job_id: jobId, limit: 50, ...pipelineParams(true) }
      if (pipelineOnlyNew) params.unseen = true
      if (cursor) params.cursor = cursor
      const { data } = await api.get('/api/v1/talent-pool', { params })
      const items = data.items ?? []
      setPipeline((prev) => (reset ? items : [...prev, ...items]))
      setPipelineCursor(data.next_cursor ?? null)
      setPipelineTotal(data.total ?? null)
    } catch {
      setPipelineError('Failed to load the talent pipeline. Please try again.')
    } finally {
      setPipelineLoading(false)
    }
  }, [jobId, pipelineParams, pipelineOnlyNew])

  // Load pipeline profiles when the Pipeline tab is activated or a filter changes
  useEffect(() => {
    if (mainTab !== 'pipeline') return
    loadPipeline(true)
  }, [mainTab, loadPipeline])

  // Load AI talent matches when that tab is activated
  useEffect(() => {
    if (mainTab !== 'ai-matches') return
    fetchTalentMatches()
  }, [mainTab, fetchTalentMatches])

  // Candidates with no usable score (CV could not be read, or scoring failed), and
  // putting them back in the queue. After a press the lists are loaded again, so the
  // rows that were reset no longer say "could not read".
  const { status: rescoreStatus, working: rescoring, result: rescoreResult,
    rescore, dismissResult: dismissRescoreResult } = useRescore(jobId)
  const handleRescore = useCallback(async (body) => {
    const outcome = await rescore(body)
    if (!outcome.ok) {
      showToast(outcome.message)
      return outcome
    }
    fetchApplicants(activeTab, null, true)
    if (mainTab === 'pipeline') loadPipeline(true)
    if (body && Object.keys(body).length > 0) showToast(describeRescore(outcome.data))
    return outcome
  }, [rescore, showToast, fetchApplicants, activeTab, mainTab, loadPipeline])

  const sortedApplicants = [...applicants].sort((a, b) => {
    if (sortBy === 'match_score') {
      return (b.match_score ?? -1) - (a.match_score ?? -1)
    }
    return 0 // ai_score sort is handled server-side; date is default order
  })

  return (
    <>
      <Navbar />

      <main className="min-h-screen bg-background pt-16">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10">

          <Link
            to="/employer/jobs"
            className="inline-flex items-center gap-1.5 text-sm text-text-muted hover:text-text mb-6 transition-colors"
          >
            <ArrowLeft size={16} />
            Back to jobs
          </Link>

          {/* On a phone the button sits under the title instead of squeezing it */}
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between mb-6">
            <h1 className="text-xl sm:text-2xl font-bold text-text">
              Applicants{jobTitle ? ` for ${jobTitle}` : ''}
            </h1>
            <Button variant="outline" size="sm" onClick={() => setShareOpen(true)}
              className="flex items-center gap-1.5 self-start sm:self-auto whitespace-nowrap">
              <Share2 size={14} /> Share with client
            </Button>
          </div>

          <RescoreBar
            status={rescoreStatus}
            working={rescoring}
            result={rescoreResult}
            onRescore={handleRescore}
            onDismissResult={dismissRescoreResult}
          />

          {/* Main tab switcher - Applicants vs Pipeline */}
          {/* On a phone the four tabs are one row you can swipe, so the page itself never
              gets wider than the screen */}
          <div className="flex gap-1 p-1 bg-surface-muted rounded-xl border border-border mb-6 w-full sm:w-fit overflow-x-auto">
            {[
              { key: 'applicants', label: 'Applicants' },
              { key: 'pipeline', label: 'Talent Pipeline' },
              { key: 'ai-matches', label: 'Talent Matches' },
              { key: 'interview-list', label: 'Interview List' },
            ].map(({ key, label }) => (
              <button key={key} onClick={() => { setMainTab(key); if (key === 'ai-matches') setNewMatchCount(0) }}
                className={cn(
                  'px-4 py-1.5 rounded-lg text-sm font-medium transition-all flex items-center gap-1.5 whitespace-nowrap flex-shrink-0',
                  mainTab === key
                    ? 'bg-white text-text shadow-sm border border-border'
                    : 'text-text-muted hover:text-text'
                )}>
                {label}
                {key === 'ai-matches' && newMatchCount > 0 && (
                  <span className="inline-flex items-center justify-center w-4 h-4 rounded-full bg-brand-amber text-white text-[9px] font-bold leading-none">
                    {newMatchCount > 9 ? '9+' : newMatchCount}
                  </span>
                )}
                {/* Applicants and CVs not opened yet, so the employer is told before opening the tab */}
                {(key === 'applicants' ? newApplicantCount : key === 'pipeline' ? pipelineNewCount : 0) > 0 && (
                  <span
                    data-testid={`${key}-new-count`}
                    className="inline-flex items-center justify-center min-w-4 h-4 px-1 rounded-full bg-brand-blue text-white text-[9px] font-bold leading-none"
                  >
                    {Math.min(key === 'applicants' ? newApplicantCount : pipelineNewCount, 99)}
                  </span>
                )}
              </button>
            ))}
          </div>

          {/* Filter tabs + sort control */}
          {mainTab === 'pipeline' ? (
            <PipelineTab
              profiles={pipeline}
              loading={pipelineLoading}
              error={pipelineError}
              total={pipelineTotal}
              hasMore={Boolean(pipelineCursor)}
              filters={pipelineFilters}
              jobId={jobId}
              onProfileClick={setSelectedProfile}
              onSeen={handlePipelineSeen}
              onlyNew={pipelineOnlyNew}
              newCount={pipelineNewCount}
              onShowNew={setPipelineOnlyNew}
              interviewList={interviewList}
              onRefresh={() => { loadPipeline(true); loadPipelineNewCount() }}
              onLoadMore={() => loadPipeline(false, pipelineCursor)}
            />
          ) : mainTab === 'ai-matches' ? (
            <AiMatchesTab
              matches={aiMatches}
              loading={aiMatchesLoading}
              error={aiMatchesError}
              notReady={aiMatchesNotReady}
              planRequired={aiMatchesPlanRequired}
              onRefresh={() => fetchTalentMatches()}
              onScored={() => fetchTalentMatches(20, { silent: true })}
              jobId={jobId}
              creditsBalance={creditsBalance}
              creditsLoading={creditsLoading}
              onCreditSpent={refetchCredits}
              onError={showToast}
              savedCandidates={savedCandidates}
              interviewList={interviewList}
            />
          ) : mainTab === 'interview-list' ? (
            <InterviewListTab jobId={jobId} job={job} onJobUpdated={setJob} onProfileClick={setSelectedProfile} />
          ) : (
          <>
          <div className="flex flex-wrap items-center justify-between gap-3 mb-6">
            {/* One swipeable row on a phone; wraps onto several rows on a wider screen */}
            <div className="flex w-full gap-1.5 overflow-x-auto pb-1 sm:w-auto sm:flex-wrap sm:overflow-visible sm:pb-0" role="tablist" aria-label="Filter applicants by status">
              {FILTER_TABS.map((tab) => {
                const selected = activeTab === tab && !(tab === 'all' && onlyNew)
                return (
                  <Fragment key={tab}>
                    <button
                      role="tab"
                      aria-selected={selected}
                      onClick={() => { setOnlyNew(false); setActiveTab(tab) }}
                      className={cn(
                        'px-3 py-1.5 rounded-full text-xs font-medium capitalize transition-colors whitespace-nowrap flex-shrink-0 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-blue',
                        selected
                          ? 'bg-brand-blue text-white'
                          : 'bg-surface border border-border text-text-muted hover:text-text'
                      )}
                    >
                      {tab === 'all' ? 'All' : STATUS_LABELS[tab]}
                    </button>
                    {/* Right after "All": the applicants not opened yet, with how many */}
                    {tab === 'all' && (
                      <NotOpenedTab
                        selected={onlyNew}
                        count={newApplicantCount}
                        onClick={() => { setActiveTab('all'); setOnlyNew(true) }}
                      />
                    )}
                  </Fragment>
                )
              })}
            </div>

            <div className="flex items-center gap-2">
              <label htmlFor="sort-select" className="text-xs text-text-muted whitespace-nowrap">Sort by:</label>
              <div className="relative">
                <select
                  id="sort-select"
                  value={sortBy}
                  onChange={(e) => setSortBy(e.target.value)}
                  className="appearance-none text-xs rounded-lg border border-border bg-background pl-3 pr-7 py-1.5 focus:outline-none focus:ring-2 focus:ring-brand-blue"
                >
                  {SORT_OPTIONS.map((o) => (
                    <option key={o.value} value={o.value}>{o.label}</option>
                  ))}
                </select>
                <ChevronDown size={12} className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-text-muted" />
              </div>
            </div>
          </div>

          {error && (
            <p className="text-sm text-red-600 mb-4" role="alert">{error}</p>
          )}

          {loading && applicants.length === 0 && (
            <div className="space-y-3">
              {Array.from({ length: 5 }).map((_, i) => <SkeletonCard key={i} />)}
            </div>
          )}

          {!loading && applicants.length === 0 && !error && (
            <div className="text-center py-20">
              <p className="text-lg font-semibold text-text mb-1">
                {onlyNew ? 'You have opened every applicant' : 'No applicants yet'}
              </p>
              <p className="text-sm text-text-muted">
                {onlyNew
                  ? 'New applicants will show here until you open them.'
                  : activeTab === 'all'
                    ? 'Applications will appear here once candidates apply.'
                    : `No ${STATUS_LABELS[activeTab] ?? activeTab} applicants.`}
              </p>
            </div>
          )}

          {applicants.length > 0 && (
            <div className="space-y-3">
              {sortedApplicants.map((app) => (
                <ApplicantCard
                  key={app.id}
                  application={app}
                  jobId={jobId}
                  job={job}
                  onJobUpdated={setJob}
                  onError={showToast}
                  savedCandidates={savedCandidates}
                  interviewList={interviewList}
                  onRescore={() => handleRescore({ application_id: app.id })}
                  onSeen={handleApplicantSeen}
                />
              ))}
            </div>
          )}

          {hasMore && (
            <div className="flex justify-center mt-8">
              <Button
                variant="outline"
                onClick={() => fetchApplicants(activeTab, cursor, false)}
                disabled={loading}
              >
                {loading ? 'Loading…' : 'Load more'}
              </Button>
            </div>
          )}
          </>
          )}

        </div>
      </main>

      {/* Error toast */}
      {toast && (
        <div
          role="alert"
          aria-live="assertive"
          className="fixed bottom-4 left-4 right-4 sm:left-auto sm:bottom-6 sm:right-6 z-50 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm font-medium text-red-700 shadow-md"
        >
          {toast}
          {isPlanLimitMessage(toast) && <PlanUpgradeLink />}
        </div>
      )}

      {/* Share modal */}
      {shareOpen && <ShareModal jobId={jobId} onClose={() => setShareOpen(false)} />}

      {/* Talent pool profile detail panel */}
      {selectedProfile && (
        <TalentPoolProfilePanel
          profile={selectedProfile}
          onClose={() => setSelectedProfile(null)}
          onRescore={() => handleRescore({ talent_pool_profile_id: selectedProfile.id })}
        />
      )}

      <Footer />
    </>
  )
}
