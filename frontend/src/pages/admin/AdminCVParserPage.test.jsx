import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

vi.mock('@/lib/api', () => ({ default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() } }))
vi.mock('@/components/admin/AdminLayout', () => ({
  default: ({ children }) => <div>{children}</div>,
}))
vi.mock('@/context/AuthContext', () => ({ useAuth: () => ({ user: { role: 'ADMIN' } }) }))

import api from '@/lib/api'
import AdminCVParserPage from './AdminCVParserPage'

function flagged(overrides = {}) {
  return {
    id: 'sub-1',
    filename: 'scan.pdf',
    uploaded_by_email: 'ops@elevare.example.com',
    parse_status: 'flagged',
    flag_reasons: ['Scanned PDF — OCR used'],
    parsed_data: { full_name: 'Curriculum Vitae', current_title: 'Page 1', skills: ['Excel'] },
    created_at: '2026-12-14T10:00:00Z',
    talent_pool_profile_id: 'tp-1',
    removed_from_pool: false,
    candidate_owned: false,
    ...overrides,
  }
}

function showList(items) {
  api.get.mockImplementation((url) => {
    if (url === '/api/v1/cv-parsing/submissions') {
      return Promise.resolve({ data: { items, next_cursor: null } })
    }
    return Promise.resolve({ data: { month: '2026-12', total_cost_usd: 0, total_llm_calls: 0 } })
  })
}

async function openFirst() {
  render(<AdminCVParserPage />)
  fireEvent.click(await screen.findByText('scan.pdf'))
}

describe('AdminCVParserPage: reviewing a flagged CV', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('approves a flagged CV and says it was approved after review', async () => {
    showList([flagged()])
    api.post.mockResolvedValueOnce({ data: flagged({ parse_status: 'completed' }) })
    await openFirst()

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/api/v1/cv-parsing/submissions/sub-1/approve')
    )
    expect(await screen.findByText('Approved after review.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument()
  })

  it('sends the corrected details, then shows them', async () => {
    showList([flagged()])
    api.patch.mockResolvedValueOnce({
      data: flagged({ parsed_data: { full_name: 'Ada Obi', skills: ['Costing', 'Excel'] } }),
    })
    await openFirst()

    fireEvent.click(screen.getByRole('button', { name: 'Edit details' }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: ' Ada Obi ' } })
    fireEvent.change(screen.getByLabelText('Skills (separate with commas)'), {
      target: { value: 'Costing, , Excel' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    await waitFor(() => expect(api.patch).toHaveBeenCalled())
    const [url, body] = api.patch.mock.calls[0]
    expect(url).toBe('/api/v1/cv-parsing/submissions/sub-1/fields')
    expect(body).toMatchObject({ full_name: 'Ada Obi', skills: ['Costing', 'Excel'] })
    expect(await screen.findByText('Ada Obi')).toBeInTheDocument()
  })

  it('refuses years of experience that are not a whole number, without calling the server', async () => {
    showList([flagged()])
    await openFirst()

    fireEvent.click(screen.getByRole('button', { name: 'Edit details' }))
    fireEvent.change(screen.getByLabelText('Years Experience'), { target: { value: 'five' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('whole number')
    expect(api.patch).not.toHaveBeenCalled()
  })

  it('asks before removing it from the pool', async () => {
    showList([flagged()])
    api.post.mockResolvedValueOnce({ data: {} })
    await openFirst()

    fireEvent.click(screen.getByRole('button', { name: 'Remove from pool' }))
    expect(api.post).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith('/api/v1/talent-pool/tp-1/remove-from-pool')
    )
    expect(await screen.findByText('This CV has been removed from the pool.')).toBeInTheDocument()
  })

  it("shows the server's reason when approving is refused", async () => {
    showList([flagged()])
    api.post.mockRejectedValueOnce({
      response: {
        status: 422,
        data: {
          code: 'CV_NOT_USABLE',
          message: 'Nothing usable was read from this CV. Add at least one skill before approving it.',
        },
      },
    })
    await openFirst()

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Add at least one skill')
  })

  it("leaves a candidate's own CV to them", async () => {
    showList([flagged({ candidate_owned: true })])
    await openFirst()

    expect(screen.getByText(/only they can change it/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument()
  })
})
