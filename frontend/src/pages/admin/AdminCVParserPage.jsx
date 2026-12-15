import { useCallback, useEffect, useRef, useState } from 'react'
import { Upload, X, FileText, RefreshCw, ExternalLink, Download } from 'lucide-react'
import AdminLayout from '@/components/admin/AdminLayout'
import { AdminTable, Th, Td, Pagination } from '@/components/admin/AdminTable'
import CVParseStatusBadge from '@/components/admin/CVParseStatusBadge'
import { useToast } from '@/components/admin/Toast'
import { useCVParser } from '@/hooks/useCVParser'
import { useAuth } from '@/context/AuthContext'

const TERMINAL = ['completed', 'failed', 'flagged']
const STATUSES = ['', 'pending', 'processing', 'completed', 'flagged', 'failed']

// ─── File card shown in the upload zone ───────────────────────────────────────
function FileCard({ file, submission, onRemove, onPoll }) {
  const status = submission?.parse_status ?? 'pending'

  useEffect(() => {
    if (!submission || TERMINAL.includes(status)) return
    const timer = setInterval(() => onPoll(submission.id), 3000)
    return () => clearInterval(timer)
  }, [submission, status, onPoll])

  return (
    <div className="flex items-center justify-between p-3 rounded-lg border border-border bg-surface text-sm">
      <div className="flex items-center gap-2 min-w-0">
        <FileText size={16} className="shrink-0 text-text-muted" />
        <span className="truncate text-text">{file.name}</span>
        <span className="text-text-muted shrink-0">
          ({(file.size / 1024).toFixed(0)} KB)
        </span>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        <CVParseStatusBadge status={status} />
        {!submission && (
          <button onClick={() => onRemove(file)} aria-label="Remove file"
            className="text-text-muted hover:text-red-500 transition-colors">
            <X size={14} />
          </button>
        )}
      </div>
    </div>
  )
}

// ─── Result detail panel ──────────────────────────────────────────────────────
// The fields an admin can correct on a flagged CV. Email is left out on purpose: it is how the
// same person is recognised across CVs, so it is not changed here.
const EDITABLE = [
  { key: 'full_name', label: 'Name' },
  { key: 'current_title', label: 'Current Title' },
  { key: 'seniority_level', label: 'Seniority' },
  { key: 'years_experience', label: 'Years Experience', type: 'number' },
  { key: 'location', label: 'Location' },
  { key: 'phone', label: 'Phone' },
]

function errorMessage(err) {
  if (!err?.response) return 'We could not reach the server. Check your connection and try again.'
  const message = err.response.data?.message
  return typeof message === 'string' ? message : 'Something went wrong. Please try again.'
}

// ─── Correcting what was read from a flagged CV ───────────────────────────────
function FlaggedFieldsForm({ submission, onSave, onCancel }) {
  const data = submission.parsed_data ?? {}
  const [values, setValues] = useState(() => ({
    ...Object.fromEntries(EDITABLE.map(({ key }) => [key, data[key] ?? ''])),
    skills: (data.skills ?? []).join(', '),
    summary: data.summary ?? '',
  }))
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)

  const set = (key) => (e) => setValues((v) => ({ ...v, [key]: e.target.value }))

  const submit = async (e) => {
    e.preventDefault()
    if (saving) return
    const years = String(values.years_experience).trim()
    if (years && !/^\d+$/.test(years)) {
      setError('Years of experience must be a whole number.')
      return
    }
    const fields = {
      ...Object.fromEntries(EDITABLE.map(({ key }) => [key, String(values[key]).trim() || null])),
      years_experience: years ? Number(years) : null,
      skills: values.skills.split(',').map((s) => s.trim()).filter(Boolean),
      summary: values.summary.trim() || null,
    }
    setSaving(true)
    setError(null)
    try {
      await onSave(fields)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  const input =
    'w-full rounded-lg border border-border px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-brand-blue'

  return (
    <form onSubmit={submit} className="space-y-3" aria-label="Correct CV details">
      <div className="grid grid-cols-2 gap-3">
        {EDITABLE.map(({ key, label, type }) => (
          <label key={key} className="text-xs text-text-muted space-y-1">
            <span>{label}</span>
            <input
              type="text"
              inputMode={type === 'number' ? 'numeric' : undefined}
              value={values[key]}
              onChange={set(key)}
              className={input}
            />
          </label>
        ))}
      </div>
      <label className="block text-xs text-text-muted space-y-1">
        <span>Skills (separate with commas)</span>
        <input value={values.skills} onChange={set('skills')} className={input} />
      </label>
      <label className="block text-xs text-text-muted space-y-1">
        <span>Summary</span>
        <textarea value={values.summary} onChange={set('summary')} rows={4} className={input} />
      </label>
      {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
      <div className="flex gap-2">
        <button type="submit" disabled={saving}
          className="px-4 py-2 text-sm rounded-lg bg-brand-blue text-white hover:bg-brand-blue/90 disabled:opacity-40 transition-colors">
          {saving ? 'Saving…' : 'Save changes'}
        </button>
        <button type="button" onClick={onCancel} disabled={saving}
          className="px-4 py-2 text-sm rounded-lg border border-border text-text-muted hover:bg-surface-muted transition-colors">
          Cancel
        </button>
      </div>
    </form>
  )
}

// ─── Approve / correct / remove a flagged CV (admins) ─────────────────────────
function FlaggedReview({ submission, onEdit, onApprove, onRemove }) {
  const [busy, setBusy] = useState(null) // 'approve' | 'remove'
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [error, setError] = useState(null)

  if (submission.candidate_owned) {
    return (
      <p className="text-sm text-text-muted">
        This is a candidate's own CV, so only they can change it.
      </p>
    )
  }

  const run = async (kind, action) => {
    if (busy) return
    setBusy(kind)
    setError(null)
    try {
      await action()
      setConfirmRemove(false)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(null)
    }
  }

  const inPool = submission.talent_pool_profile_id && !submission.removed_from_pool

  return (
    <div className="space-y-2">
      <p className="text-xs text-text-muted">
        Check the details against the CV. Correct anything that was read wrong, then approve it so
        it shows in matches and search, or remove it from the pool.
      </p>
      <div className="flex gap-2 flex-wrap">
        <button onClick={onEdit} disabled={!!busy}
          className="px-4 py-2 text-sm rounded-lg border border-border text-text hover:bg-surface-muted disabled:opacity-40 transition-colors">
          Edit details
        </button>
        <button onClick={() => run('approve', onApprove)} disabled={!!busy}
          className="px-4 py-2 text-sm rounded-lg bg-brand-blue text-white hover:bg-brand-blue/90 disabled:opacity-40 transition-colors">
          {busy === 'approve' ? 'Approving…' : 'Approve'}
        </button>
        {inPool && !confirmRemove && (
          <button onClick={() => setConfirmRemove(true)} disabled={!!busy}
            className="px-4 py-2 text-sm rounded-lg border border-red-200 text-red-600 hover:bg-red-50 disabled:opacity-40 transition-colors">
            Remove from pool
          </button>
        )}
      </div>
      {confirmRemove && (
        <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 space-y-2">
          <p>Remove this CV from the pool? It will no longer show anywhere. It can be put back later from the talent pool.</p>
          <div className="flex gap-2">
            <button onClick={() => run('remove', onRemove)} disabled={!!busy}
              className="px-3 py-1.5 rounded-lg bg-red-600 text-white hover:bg-red-700 disabled:opacity-40">
              {busy === 'remove' ? 'Removing…' : 'Remove'}
            </button>
            <button onClick={() => setConfirmRemove(false)} disabled={!!busy}
              className="px-3 py-1.5 rounded-lg border border-red-200 bg-white text-red-700">
              Cancel
            </button>
          </div>
        </div>
      )}
      {submission.removed_from_pool && (
        <p className="text-sm text-text-muted">This CV has been removed from the pool.</p>
      )}
      {error && <p role="alert" className="text-sm text-red-600">{error}</p>}
    </div>
  )
}

function ResultPanel({ submission, isAdmin, onDownload, onSaveFields, onApprove, onRemove, downloading }) {
  const [editing, setEditing] = useState(false)
  if (!submission) return null
  const data = submission.parsed_data ?? {}
  const isCompleted = submission.parse_status === 'completed'
  const isFailed = submission.parse_status === 'failed'
  const isFlagged = submission.parse_status === 'flagged'

  return (
    <div className="rounded-xl border border-border bg-surface p-5 space-y-4">
      {isFlagged && (
        <div className="rounded-lg bg-amber-50 border border-amber-200 p-3 text-sm text-amber-800">
          <strong>Flagged for review:</strong>{' '}
          {submission.flag_reasons?.join(', ')}
        </div>
      )}
      {isCompleted && submission.flag_reasons?.length > 0 && (
        <div className="rounded-lg bg-emerald-50 border border-emerald-200 p-3 text-sm text-emerald-800">
          <strong>Approved after review.</strong> It was flagged for: {submission.flag_reasons.join(', ')}
        </div>
      )}
      {isFailed && (
        <div className="rounded-lg bg-red-50 border border-red-200 p-3 text-sm text-red-700">
          Parsing failed. Please review the CV manually.
        </div>
      )}

      {editing ? (
        <FlaggedFieldsForm
          submission={submission}
          onSave={async (fields) => {
            await onSaveFields(submission.id, fields)
            setEditing(false)
          }}
          onCancel={() => setEditing(false)}
        />
      ) : (
      <>
      <div className="grid grid-cols-2 gap-4 text-sm">
        <Field label="Name" value={data.full_name} />
        <Field label="Email" value={data.email} />
        <Field label="Phone" value={data.phone} />
        <Field label="Location" value={data.location} />
        <Field label="Current Title" value={data.current_title} />
        <Field label="Seniority" value={data.seniority_level} />
        <Field label="Years Experience" value={data.years_experience} />
        <Field label="Language" value={data.detected_language} />
      </div>

      {data.skills?.length > 0 && (
        <div>
          <p className="text-xs font-medium text-text-muted uppercase tracking-wide mb-2">Skills</p>
          <div className="flex flex-wrap gap-1.5">
            {data.skills.map((s) => (
              <span key={s} className="px-2 py-0.5 rounded-full bg-brand-blue/10 text-brand-blue text-xs">
                {s}
              </span>
            ))}
          </div>
        </div>
      )}

      {data.summary && (
        <div>
          <p className="text-xs font-medium text-text-muted uppercase tracking-wide mb-1">Summary</p>
          <p className="text-sm text-text">{data.summary}</p>
        </div>
      )}

      {isFlagged && isAdmin && (
        <FlaggedReview
          submission={submission}
          onEdit={() => setEditing(true)}
          onApprove={() => onApprove(submission.id)}
          onRemove={() => onRemove(submission)}
        />
      )}

      <div className="flex gap-2 pt-2 flex-wrap">
        {/* Open the CV itself to check what was read against it */}
        <button
          onClick={() => onDownload(submission.id)}
          disabled={downloading}
          className="flex items-center gap-1.5 px-4 py-2 text-sm rounded-lg border border-border text-text hover:bg-surface-muted disabled:opacity-40 transition-colors"
        >
          <Download size={14} />
          {downloading ? 'Preparing…' : 'Download CV'}
        </button>
      </div>
      </>
      )}
    </div>
  )
}

function Field({ label, value }) {
  return (
    <div>
      <p className="text-xs text-text-muted">{label}</p>
      <p className="font-medium text-text">{value ?? ' - '}</p>
    </div>
  )
}

// ─── Main page ────────────────────────────────────────────────────────────────
export default function AdminCVParserPage() {
  const { user } = useAuth()
  const {
    submitBatch, listSubmissions, pollSubmission, downloadCV, getMonthlyCosts, loading,
    editFlaggedFields, approveFlagged, removeFromPool,
  } = useCVParser()
  const { show, ToastContainer } = useToast()
  const dropRef = useRef(null)

  const [files, setFiles] = useState([])       // staged files before upload
  const [submissions, setSubmissions] = useState([])  // list view
  const [fileMap, setFileMap] = useState({})   // filename → submission
  const [selected, setSelected] = useState(null)      // submission shown in result panel
  const [cursor, setCursor] = useState(null)
  const [statusFilter, setStatusFilter] = useState('')
  const [downloading, setDownloading] = useState(false)
  const [costs, setCosts] = useState(null)
  const [uploading, setUploading] = useState(false)
  const [dragging, setDragging] = useState(false)

  const isAdmin = user?.role === 'ADMIN'

  // Load submissions list
  const loadSubmissions = useCallback(async (reset = true) => {
    try {
      const params = { limit: 20 }
      if (statusFilter) params.status = statusFilter
      if (!reset && cursor) params.cursor = cursor
      const data = await listSubmissions(params)
      setSubmissions((prev) => reset ? (data.items ?? []) : [...prev, ...(data.items ?? [])])
      setCursor(data.next_cursor ?? null)
    } catch { /* handled in hook */ }
  }, [statusFilter, cursor, listSubmissions])

  useEffect(() => { loadSubmissions(true) }, [statusFilter])

  // Load cost summary (admin only)
  useEffect(() => {
    if (!isAdmin) return
    getMonthlyCosts().then(setCosts).catch(() => {})
  }, [isAdmin])

  // Drag and drop
  const handleDrop = (e) => {
    e.preventDefault()
    setDragging(false)
    const dropped = Array.from(e.dataTransfer.files).filter((f) => f.type === 'application/pdf')
    addFiles(dropped)
  }

  const addFiles = (newFiles) => {
    const combined = [...files, ...newFiles].slice(0, 20)
    setFiles(combined)
  }

  const removeFile = (file) => setFiles((prev) => prev.filter((f) => f !== file))

  const handleUpload = async () => {
    if (!files.length) return
    setUploading(true)
    try {
      const results = await submitBatch(files)
      const map = {}
      results.forEach((sub, i) => { if (files[i]) map[files[i].name] = sub })
      setFileMap(map)
      setFiles([])
      await loadSubmissions(true)
      show(`${results.length} CV${results.length > 1 ? 's' : ''} submitted for parsing`)
    } catch {
      show('Upload failed', 'error')
    } finally {
      setUploading(false)
    }
  }

  const handlePoll = useCallback(async (id) => {
    try {
      const updated = await pollSubmission(id)
      setFileMap((prev) => {
        const key = Object.keys(prev).find((k) => prev[k]?.id === id)
        if (!key) return prev
        return { ...prev, [key]: updated }
      })
      // Merged, not replaced: this answer lacks the list's pool fields (talent_pool_profile_id...).
      setSubmissions((prev) => prev.map((s) => s.id === id ? { ...s, ...updated } : s))
      if (selected?.id === id) setSelected((current) => ({ ...current, ...updated }))
    } catch { /* silent */ }
  }, [selected])

  // Reviewing a flagged CV. Each handler puts the server's answer into both the list and the
  // open panel; errors are thrown back to the panel, which shows the server's message.
  const replaceSubmission = (updated) => {
    setSubmissions((prev) => prev.map((s) => (s.id === updated.id ? { ...s, ...updated } : s)))
    setSelected((current) => (current?.id === updated.id ? { ...current, ...updated } : current))
  }

  const handleSaveFields = async (id, fields) => {
    replaceSubmission(await editFlaggedFields(id, fields))
    show('Changes saved')
  }

  const handleApprove = async (id) => {
    replaceSubmission(await approveFlagged(id))
    show('CV approved. It will show in matches and search shortly.')
  }

  const handleRemove = async (submission) => {
    await removeFromPool(submission.talent_pool_profile_id)
    replaceSubmission({ id: submission.id, removed_from_pool: true })
    show('CV removed from the pool')
  }

  const handleDownload = async (id) => {
    setDownloading(true)
    try {
      const url = await downloadCV(id)
      // Open presigned URL in new tab - browser handles the download
      window.open(url, '_blank', 'noopener,noreferrer')
    } catch {
      show('Failed to generate download link', 'error')
    } finally {
      setDownloading(false)
    }
  }

  return (
    <AdminLayout>
      <ToastContainer />

      <div className="mb-6">
        <h1 className="text-2xl font-bold text-text">CV Parser</h1>
        <p className="text-sm text-text-muted mt-1">Upload CVs to extract candidate data automatically.</p>
      </div>

      {/* Cost summary - admin only */}
      {isAdmin && costs && (
        <div className="grid grid-cols-3 gap-4 mb-6">
          <CostCard label="Month" value={costs.month} />
          <CostCard label="Total Spend" value={`$${costs.total_cost_usd?.toFixed(4)}`} />
          <CostCard label="CVs Parsed" value={costs.total_llm_calls} />
        </div>
      )}

      {/* Upload zone */}
      <div
        ref={dropRef}
        onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
        onDragLeave={() => setDragging(false)}
        onDrop={handleDrop}
        className={`rounded-xl border-2 border-dashed p-8 text-center transition-colors mb-6 ${
          dragging ? 'border-brand-blue bg-brand-blue/5' : 'border-border bg-surface'
        }`}
      >
        <Upload size={32} className="mx-auto mb-3 text-text-muted" />
        <p className="text-sm text-text-muted mb-3">
          Drag and drop PDFs here, or{' '}
          <label className="text-brand-blue cursor-pointer hover:underline">
            browse
            <input
              type="file"
              accept="application/pdf"
              multiple
              className="sr-only"
              onChange={(e) => addFiles(Array.from(e.target.files))}
            />
          </label>
        </p>
        <p className="text-xs text-text-muted">PDF only · Max 20 files per batch</p>
      </div>

      {/* Staged files */}
      {files.length > 0 && (
        <div className="space-y-2 mb-4">
          {files.map((f) => (
            <FileCard
              key={f.name}
              file={f}
              submission={fileMap[f.name]}
              onRemove={removeFile}
              onPoll={handlePoll}
            />
          ))}
          <button
            onClick={handleUpload}
            disabled={uploading}
            className="mt-2 px-5 py-2 rounded-lg bg-brand-blue text-white text-sm hover:bg-brand-blue/90 disabled:opacity-50 transition-colors"
          >
            {uploading ? 'Uploading…' : `Upload ${files.length} CV${files.length > 1 ? 's' : ''}`}
          </button>
        </div>
      )}

      {/* Result panel */}
      {selected && (
        <div className="mb-6">
          <div className="flex items-center justify-between mb-2">
            <h2 className="font-semibold text-text">{selected.filename}</h2>
            <button onClick={() => setSelected(null)} className="text-text-muted hover:text-text">
              <X size={16} />
            </button>
          </div>
          <ResultPanel
            key={selected.id}
            submission={selected}
            isAdmin={isAdmin}
            onDownload={handleDownload}
            onSaveFields={handleSaveFields}
            onApprove={handleApprove}
            onRemove={handleRemove}
            downloading={downloading}
          />
        </div>
      )}

      {/* Submissions list */}
      <div className="flex items-center justify-between mb-3">
        <h2 className="font-semibold text-text">Submissions</h2>
        <div className="flex items-center gap-2">
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="text-sm rounded-lg border border-border px-3 py-1.5 focus:outline-none focus:ring-2 focus:ring-brand-blue"
            aria-label="Filter by status"
          >
            {STATUSES.map((s) => <option key={s} value={s}>{s || 'All statuses'}</option>)}
          </select>
          <button onClick={() => loadSubmissions(true)} aria-label="Refresh"
            className="p-1.5 rounded-lg border border-border text-text-muted hover:bg-surface-muted transition-colors">
            <RefreshCw size={14} />
          </button>
        </div>
      </div>

      <AdminTable isEmpty={!loading && submissions.length === 0} empty="No submissions yet.">
        <thead>
          <tr>
            <Th>Filename</Th>
            <Th>Uploaded By</Th>
            <Th>Status</Th>
            <Th>Date</Th>
            <Th>Actions</Th>
          </tr>
        </thead>
        <tbody>
          {submissions.map((s) => (
            <tr key={s.id} className="hover:bg-surface-muted/50 cursor-pointer"
              onClick={() => setSelected(s)}>
              <Td className="font-medium text-text">{s.filename}</Td>
              <Td className="text-text-muted text-xs">{s.uploaded_by_email ?? ' - '}</Td>
              <Td>
                <div className="flex items-center gap-1.5 flex-wrap">
                  <CVParseStatusBadge status={s.parse_status} />
                  {s.removed_from_pool && (
                    <span className="text-xs text-text-muted">Removed from pool</span>
                  )}
                </div>
              </Td>
              <Td className="text-text-muted text-xs">
                {new Date(s.created_at).toLocaleDateString()}
              </Td>
              <Td>
                <div className="flex items-center gap-3">
                  <button
                    onClick={(e) => { e.stopPropagation(); setSelected(s) }}
                    className="text-xs text-brand-blue hover:underline flex items-center gap-1"
                  >
                    View <ExternalLink size={10} />
                  </button>
                  <button
                    onClick={(e) => { e.stopPropagation(); handleDownload(s.id) }}
                    disabled={downloading}
                    className="text-xs text-text-muted hover:text-brand-blue flex items-center gap-1 disabled:opacity-40"
                  >
                    <Download size={10} /> Download
                  </button>
                </div>
              </Td>
            </tr>
          ))}
        </tbody>
      </AdminTable>

      <Pagination cursor={cursor} onLoadMore={() => loadSubmissions(false)} loading={loading} />
    </AdminLayout>
  )
}

function CostCard({ label, value }) {
  return (
    <div className="rounded-xl border border-border bg-surface p-4">
      <p className="text-xs text-text-muted uppercase tracking-wide">{label}</p>
      <p className="text-xl font-bold text-text mt-1">{value}</p>
    </div>
  )
}
