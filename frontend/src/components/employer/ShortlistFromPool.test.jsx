import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('@/lib/api', () => ({ default: { get: vi.fn(), post: vi.fn() } }))

import api from '@/lib/api'
import ShortlistFromPool from './ShortlistFromPool'

const URL = '/api/v1/talent-pool/jobs/job-1/shortlist'

function run(overrides = {}) {
  return {
    id: 'run-1', status: 'completed', stalled: false, cutoff: 65, requested: 50,
    total: 50, done: 50, added: 8, below_cutoff: 40, skipped: 1, could_not_score: 1,
    error: null, ...overrides,
  }
}

function renderIt(onFinished = vi.fn()) {
  render(
    <MemoryRouter>
      <ShortlistFromPool jobId="job-1" onFinished={onFinished} />
    </MemoryRouter>
  )
  return onFinished
}

describe('ShortlistFromPool', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => vi.useRealTimers())

  it('offers to start when the job has never been shortlisted', async () => {
    api.get.mockResolvedValue({ data: { run: null } })
    renderIt()
    expect(await screen.findByRole('button', { name: /shortlist from pool/i })).toBeEnabled()
  })

  it('says honestly what the last run did, and offers the next 50', async () => {
    api.get.mockResolvedValue({ data: { run: run() } })
    renderIt()
    expect(await screen.findByText(/50 CVs looked at/)).toBeInTheDocument()
    expect(screen.getByText(/8 candidates added \(scored 65 or more\)/)).toBeInTheDocument()
    expect(screen.getByText(/40 below 65, not added/)).toBeInTheDocument()
    expect(screen.getByText(/1 could not be scored/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /score the next 50/i })).toBeEnabled()
  })

  it('shows progress, blocks a second start, and reloads the list when it ends', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    api.get
      .mockResolvedValueOnce({ data: { run: run({ status: 'running', done: 10, added: 2 }) } })
      .mockResolvedValue({ data: { run: run() } })
    const onFinished = renderIt()

    expect(await screen.findByText(/10 of 50 looked at · 2 added so far/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /shortlisting/i })).toBeDisabled()

    await act(async () => { await vi.advanceTimersByTimeAsync(3100) })
    expect(api.get).toHaveBeenCalledTimes(2)
    await waitFor(() => expect(onFinished).toHaveBeenCalledTimes(1))
    expect(screen.getByText(/8 candidates added/)).toBeInTheDocument()
  })

  it('starts a run and shows it at once', async () => {
    api.get.mockResolvedValue({ data: { run: null } })
    api.post.mockResolvedValue({ data: run({ status: 'queued', total: 0, done: 0, added: 0 }) })
    renderIt()

    fireEvent.click(await screen.findByRole('button', { name: /shortlist from pool/i }))

    expect(api.post).toHaveBeenCalledWith(URL)
    expect(await screen.findByText(/finding the closest cvs/i)).toBeInTheDocument()
  })

  it('shows the plan message with an upgrade link', async () => {
    api.get.mockResolvedValue({ data: { run: null } })
    api.post.mockRejectedValue({
      response: { data: { code: 'PLAN_UPGRADE_REQUIRED', message: 'This feature requires a Professional plan or above' } },
    })
    renderIt()

    fireEvent.click(await screen.findByRole('button', { name: /shortlist from pool/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent(/professional plan/i)
    expect(screen.getByRole('link', { name: /upgrade plan/i })).toBeInTheDocument()
  })

  it('says when a run stopped part way, and lets it be started again', async () => {
    api.get.mockResolvedValue({
      data: { run: run({ status: 'running', stalled: true, done: 20, added: 3 }) },
    })
    renderIt()

    expect(await screen.findByText(/stopped before it finished \(20 of 50/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /shortlist from pool/i })).toBeEnabled()
  })

  it('shows why a run ended early', async () => {
    api.get.mockResolvedValue({
      data: { run: run({ error: "This month's scoring allowance is used up, so the rest could not be scored." }) },
    })
    renderIt()

    expect(await screen.findByText(/allowance is used up/)).toBeInTheDocument()
  })
})
