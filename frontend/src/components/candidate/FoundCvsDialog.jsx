import { useEffect, useState } from 'react'
import { FileText, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { markFoundCvsShown, unseenFoundCvs } from '@/hooks/useFoundCvs'

function formatDate(value) {
  try {
    return new Date(value).toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric' })
  } catch {
    return ''
  }
}

/**
 * FoundCvsDialog - offers the candidate the CVs Elevare already held of them (matched on their
 * verified email) to add to their CVs. They tick the ones they want: "Add selected" adds those
 * and leaves out the rest, "Don't add any" leaves them all out, "Later" closes it with nothing
 * decided (they stay on the CV page). Either way the old copies are no longer shown to employers.
 */
export function FoundCvsDialog({ found, open, ...rest }) {
  if (!open || found.length === 0) return null
  // Mounted fresh each time it opens, so the ticks and any error start over.
  return <FoundCvsBox found={found} {...rest} />
}

function FoundCvsBox({ found, onClose, onAnswer, onAdded }) {
  const [selected, setSelected] = useState(() => new Set(found.map((item) => item.id)))
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState(null)

  const toggle = (id) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const submit = async (addIds) => {
    setSaving(true)
    setError(null)
    const add = addIds
    const decline = found.map((item) => item.id).filter((id) => !add.includes(id))
    try {
      const result = await onAnswer({ add, decline })
      if (result?.added?.length) onAdded?.(result.added)
      onClose()
    } catch (err) {
      setError(err.message)
    } finally {
      setSaving(false)
    }
  }

  const plural = found.length > 1

  return (
    <div
      className="fixed inset-0 z-[9999] flex items-center justify-center bg-black/50 px-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="found-cvs-title"
    >
      <div className="relative w-full max-w-lg rounded-xl border border-border bg-surface shadow-lg max-h-[90vh] overflow-y-auto">
        <div className="flex items-center justify-between border-b border-border px-6 py-4">
          <h2 id="found-cvs-title" className="text-base font-semibold text-text">
            {plural ? 'We found CVs of yours' : 'We found a CV of yours'}
          </h2>
          <button
            type="button"
            onClick={onClose}
            disabled={saving}
            aria-label="Close"
            className="rounded-md p-1 text-text-muted hover:text-text hover:bg-background"
          >
            <X size={18} />
          </button>
        </div>

        <div className="px-6 py-5 space-y-4">
          <p className="text-sm text-text-muted">
            {plural ? 'These CVs were' : 'This CV was'} sent to Elevare with your email address
            before you joined. Choose any you want to keep in your CVs. Employers now see only
            your own profile, whatever you choose.
          </p>

          <ul className="space-y-2">
            {found.map((item) => (
              <li key={item.id}>
                <label className="flex items-center gap-3 rounded-lg border border-border px-3 py-2 cursor-pointer hover:bg-background">
                  <input
                    type="checkbox"
                    checked={selected.has(item.id)}
                    onChange={() => toggle(item.id)}
                    disabled={saving}
                  />
                  <FileText size={16} className="text-text-muted flex-shrink-0" />
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-text">{item.filename}</span>
                    <span className="block text-xs text-text-muted">Received {formatDate(item.received_at)}</span>
                  </span>
                </label>
              </li>
            ))}
          </ul>

          {error && <p role="alert" className="text-sm text-red-700">{error}</p>}

          <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
            <Button variant="ghost" onClick={onClose} disabled={saving}>Later</Button>
            <Button variant="outline" onClick={() => submit([])} disabled={saving}>Don&apos;t add any</Button>
            <Button onClick={() => submit([...selected])} disabled={saving || selected.size === 0}>
              {saving ? 'Saving…' : 'Add selected'}
            </Button>
          </div>
        </div>
      </div>
    </div>
  )
}

/**
 * FoundCvsPrompt - opens FoundCvsDialog by itself, once for each CV found (the candidate's first
 * visit after verifying their email, or their next login for older accounts).
 */
export function FoundCvsPrompt({ userId, foundCvs, onAdded, ready = true }) {
  const { found, loading, answer } = foundCvs
  const [open, setOpen] = useState(false)
  // Decided once, as soon as the list has loaded and the page is ready for it (``ready`` is
  // false while the first-login tour is still to come), during render, not in an effect.
  const [decided, setDecided] = useState(false)
  if (!decided && ready && !loading && userId) {
    setDecided(true)
    if (unseenFoundCvs(found, userId).length > 0) setOpen(true)
  }

  // Remember what was shown (outside React), so it opens by itself only once.
  useEffect(() => {
    if (open) markFoundCvsShown(found, userId)
  }, [open, found, userId])

  return (
    <FoundCvsDialog
      found={found}
      open={open}
      onClose={() => setOpen(false)}
      onAnswer={answer}
      onAdded={onAdded}
    />
  )
}
