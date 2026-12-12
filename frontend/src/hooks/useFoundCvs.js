import { useCallback, useEffect, useState } from 'react'
import api from '@/lib/api'

/**
 * useFoundCvs - the CVs Elevare already held of this candidate (sent by email, or added by
 * Elevare before they signed up), matched on their verified email, that they have not answered.
 *
 * GET  /api/v1/candidates/me/found-cvs          -> [{ id, filename, received_at }]
 * POST /api/v1/candidates/me/found-cvs/answer   { add: [id], decline: [id] }
 *                                               -> { added: [CandidateCvsResponse], declined }
 * Errors on answer: 422 FOUND_CV_LIMIT (more than 5 CVs), 404 FOUND_CV_NOT_FOUND (already answered).
 * Asking for the list also links any new match on the server, so it is asked once per mount.
 */
export function useFoundCvs() {
  const [found, setFound] = useState([])
  const [loading, setLoading] = useState(true)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let cancelled = false
    api.get('/api/v1/candidates/me/found-cvs')
      .then(({ data }) => { if (!cancelled) setFound(Array.isArray(data) ? data : []) })
      .catch(() => { if (!cancelled) setFound([]) }) // nothing to offer is the safe reading
      .finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [tick])

  const load = useCallback(() => setTick((value) => value + 1), [])

  // Throws with the server's message, for the dialog to show.
  const answer = useCallback(async ({ add = [], decline = [] }) => {
    try {
      const { data } = await api.post('/api/v1/candidates/me/found-cvs/answer', { add, decline })
      const answered = new Set([...add, ...decline])
      setFound((prev) => prev.filter((item) => !answered.has(item.id)))
      return data
    } catch (err) {
      const message = err?.response?.data?.message
      if (err?.response?.data?.code === 'FOUND_CV_NOT_FOUND') load()
      throw new Error(
        typeof message === 'string' && message ? message : 'We could not save your choice. Please try again.',
        { cause: err },
      )
    }
  }, [load])

  return { found, loading, answer, reload: load }
}

// The pop-up opens by itself once for each found CV: a CV it has already been shown for waits
// on the CV page instead, so closing it with "Later" is not asked again at every visit.
const SHOWN_KEY = 'elevare.foundCvsShown'

export function unseenFoundCvs(found, userId) {
  try {
    const shown = JSON.parse(localStorage.getItem(`${SHOWN_KEY}.${userId}`) ?? '[]')
    return found.filter((item) => !shown.includes(item.id))
  } catch {
    return found
  }
}

export function markFoundCvsShown(found, userId) {
  try {
    const key = `${SHOWN_KEY}.${userId}`
    const shown = JSON.parse(localStorage.getItem(key) ?? '[]')
    const next = Array.from(new Set([...shown, ...found.map((item) => item.id)])).slice(-50)
    localStorage.setItem(key, JSON.stringify(next))
  } catch {
    /* storage blocked: the pop-up may simply show again */
  }
}
