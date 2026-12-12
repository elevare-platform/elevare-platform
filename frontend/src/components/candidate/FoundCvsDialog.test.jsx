import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { FoundCvsDialog, FoundCvsPrompt } from './FoundCvsDialog'

const FOUND = [
  { id: 'a', filename: 'ada-cv.pdf', received_at: '2026-10-02T09:00:00Z' },
  { id: 'b', filename: 'ada-old.pdf', received_at: '2026-08-15T09:00:00Z' },
]

describe('FoundCvsDialog', () => {
  it('adds the ticked CVs and leaves out the others', async () => {
    const onAnswer = vi.fn().mockResolvedValue({ added: [{ id: 'cv1' }], declined: 1 })
    const onAdded = vi.fn()
    const onClose = vi.fn()
    render(<FoundCvsDialog found={FOUND} open onClose={onClose} onAnswer={onAnswer} onAdded={onAdded} />)

    expect(screen.getByRole('dialog', { name: 'We found CVs of yours' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox', { name: /ada-old\.pdf/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add selected' }))

    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(onAnswer).toHaveBeenCalledWith({ add: ['a'], decline: ['b'] })
    expect(onAdded).toHaveBeenCalledWith([{ id: 'cv1' }])
  })

  it('"Don\'t add any" leaves them all out, and "Later" decides nothing', async () => {
    const onAnswer = vi.fn().mockResolvedValue({ added: [], declined: 2 })
    const onClose = vi.fn()
    render(<FoundCvsDialog found={FOUND} open onClose={onClose} onAnswer={onAnswer} />)

    fireEvent.click(screen.getByRole('button', { name: 'Later' }))
    expect(onAnswer).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: "Don't add any" }))
    await waitFor(() => expect(onAnswer).toHaveBeenCalledWith({ add: [], decline: ['a', 'b'] }))
  })

  it('keeps the dialog open and shows the reason when the answer is refused', async () => {
    const onAnswer = vi.fn().mockRejectedValue(new Error('You can keep up to 5 CVs. Choose fewer, or delete a CV first.'))
    const onClose = vi.fn()
    render(<FoundCvsDialog found={FOUND} open onClose={onClose} onAnswer={onAnswer} />)

    fireEvent.click(screen.getByRole('button', { name: 'Add selected' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('You can keep up to 5 CVs')
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe('FoundCvsPrompt', () => {
  beforeEach(() => {
    // This Node gives jsdom no localStorage; a plain one stands in.
    const store = new Map()
    vi.stubGlobal('localStorage', {
      getItem: (key) => (store.has(key) ? store.get(key) : null),
      setItem: (key, value) => store.set(key, String(value)),
      clear: () => store.clear(),
    })
  })

  it('opens by itself once for the CVs found, not again on the next visit', async () => {
    const foundCvs = { found: FOUND.slice(0, 1), loading: false, answer: vi.fn() }
    const first = render(<FoundCvsPrompt userId="u1" foundCvs={foundCvs} />)
    expect(await screen.findByRole('dialog', { name: 'We found a CV of yours' })).toBeInTheDocument()
    first.unmount()

    render(<FoundCvsPrompt userId="u1" foundCvs={foundCvs} />)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('waits for the first-login tour, then opens', async () => {
    const foundCvs = { found: FOUND.slice(0, 1), loading: false, answer: vi.fn() }
    const view = render(<FoundCvsPrompt userId="u2" foundCvs={foundCvs} ready={false} />)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

    view.rerender(<FoundCvsPrompt userId="u2" foundCvs={foundCvs} ready />)
    expect(await screen.findByRole('dialog', { name: 'We found a CV of yours' })).toBeInTheDocument()
  })

  it('stays closed when nothing was found', () => {
    render(<FoundCvsPrompt userId="u1" foundCvs={{ found: [], loading: false, answer: vi.fn() }} />)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })
})
