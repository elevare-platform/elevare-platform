import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('@/lib/api', () => ({ default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() } }))
vi.mock('@/components/layout/Navbar', () => ({ default: () => null }))
vi.mock('@/components/layout/Footer', () => ({ default: () => null }))

import api from '@/lib/api'
import MailIngestionPage from './MailIngestionPage'

const LIST = '/api/v1/ingestion/integrations'

function run(status, overrides = {}) {
  return {
    id: 'run-1',
    status,
    total_emails_found: 200,
    emails_processed: 150,
    emails_skipped: 50,
    emails_failed: 0,
    emails_deduplicated: 0,
    created_at: '2026-12-08T10:00:00Z',
    completed_at: null,
    error_message: null,
    ...overrides,
  }
}

let server // what the API currently answers

beforeEach(() => {
  vi.clearAllMocks()
  server = { latest: null, run: run('RUNNING') }
  api.get.mockImplementation(async (url) =>
    url === LIST
      ? {
          data: [
            {
              id: 'box-1',
              provider: 'ZOHO',
              status: 'CONNECTED',
              email_address: 'careers@example.com|123',
              last_synced_at: null,
              latest_run: server.latest,
            },
          ],
        }
      : { data: server.run }
  )
  api.post.mockImplementation(async () => {
    server.latest = server.run
    return { data: server.run }
  })
})

async function openPanel() {
  render(<MemoryRouter><MailIngestionPage /></MemoryRouter>)
  fireEvent.click(await screen.findByRole('button', { name: /import cvs/i }))
}

async function startImport() {
  await openPanel()
  fireEvent.click(screen.getByRole('button', { name: 'Start Import' }))
}

const runPolls = () => api.get.mock.calls.filter(([url]) => url.includes('/runs/')).length

describe('MailIngestionPage', () => {
  it('imports the whole mailbox, with no job or search to choose', async () => {
    await startImport()

    expect(await screen.findByText('Import running in background')).toBeInTheDocument()
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(api.post).toHaveBeenCalledWith(`${LIST}/box-1/import`, {})
  })

  it('says a failed import did not finish, never that it is complete', async () => {
    server.run = run('FAILED', { error_message: 'Zoho refused the login for now' })
    await startImport()

    expect(await screen.findByText('Import did not finish')).toBeInTheDocument()
    expect(screen.getAllByText('Zoho refused the login for now').length).toBeGreaterThan(0)
    expect(screen.queryByText('Import complete')).not.toBeInTheDocument()
    expect(screen.queryByText('Import running in background')).not.toBeInTheDocument()
  })

  it('says a completed import is complete, and stops asking about it', async () => {
    server.run = run('COMPLETED')
    await startImport()

    expect(await screen.findByText('Import complete')).toBeInTheDocument()
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(runPolls()).toBe(1)
  })

  it('shows the running import again when the panel is closed and reopened', async () => {
    await startImport()
    fireEvent.click(await screen.findByRole('button', { name: 'Run in background' }))

    fireEvent.click(await screen.findByRole('button', { name: /view progress/i }))

    expect(await screen.findByText('Import running in background')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Start Import' })).not.toBeInTheDocument()
  })

  it('shows why a second import was refused, and the one already running', async () => {
    api.post.mockImplementation(async () => {
      server.latest = server.run
      throw { response: { status: 409, data: { message: 'An import is already running' } } }
    })
    await startImport()

    expect(await screen.findByText('An import is already running')).toBeInTheDocument()
    expect(await screen.findByText('Import running in background')).toBeInTheDocument()
  })

  it('does not say "no mailboxes" when the list could not be loaded', async () => {
    api.get.mockRejectedValueOnce(new Error('network'))
    render(<MemoryRouter><MailIngestionPage /></MemoryRouter>)

    expect(await screen.findByText('Your mailboxes could not be loaded.')).toBeInTheDocument()
    expect(screen.queryByText('No mailboxes connected')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.getByText('careers@example.com')).toBeInTheDocument())
  })
})
