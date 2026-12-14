// @vitest-environment jsdom

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import App from './App'
import { saveWorkspaceState } from './workspaceState'

const apiMocks = vi.hoisted(() => ({
  loginUrl: vi.fn((r = '/') => `/api/auth/login?return_to=${encodeURIComponent(r)}`),
  authConfig: vi.fn(),
  me: vi.fn(),
  adminLogin: vi.fn(),
  logout: vi.fn(),
  jobs: vi.fn(),
}))

vi.mock('./api', () => ({ api: apiMocks }))
vi.mock('./logger', () => ({ log: vi.fn(), debugLog: vi.fn() }))

const devUser = {
  subject_id: 'shared-workspace',
  workspace_id: 'shared-workspace',
  login: 'shared-workspace',
  username: 'shared-workspace',
  roles: ['engineer', 'stakeholder', 'viewer'],
  auth_method: 'dev_local',
  is_admin: false,
}
const adminUser = {
  ...devUser,
  login: 'admin',
  username: 'admin',
  roles: ['admin', 'curator', 'stakeholder', 'engineer', 'viewer'],
  auth_method: 'admin_shared',
  is_admin: true,
}
const ssoViewer = {
  subject_id: 'oid-viewer-1',
  workspace_id: 'oid-viewer-1',
  login: 'viewer1',
  username: 'viewer1',
  roles: ['viewer'],
  auth_method: 'entra_oidc',
  is_admin: false,
}
const ssoEngineer = {
  subject_id: 'oid-eng-1',
  workspace_id: 'oid-eng-1',
  login: 'alice',
  username: 'alice',
  roles: ['engineer'],
  auth_method: 'entra_oidc',
  is_admin: false,
}

const deferred = () => {
  let resolve
  const promise = new Promise((done) => { resolve = done })
  return { promise, resolve }
}

async function openAdmin() {
  const button = await screen.findByRole('button', { name: 'Admin', exact: true })
  await waitFor(() => expect(button.disabled).toBe(false))
  fireEvent.click(button)
  expect(screen.getByRole('dialog', { name: 'Admin mode' })).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'test-password' } })
  fireEvent.click(screen.getByRole('button', { name: 'Enter Admin' }))
}

describe('Authenticated RBAC workspace shell', () => {
  beforeEach(() => {
    localStorage.clear()
    sessionStorage.clear()
    window.history.replaceState(null, '', '/')
    vi.resetAllMocks()
    apiMocks.loginUrl.mockImplementation((r = '/') => `/api/auth/login?return_to=${encodeURIComponent(r)}`)
    apiMocks.authConfig.mockResolvedValue({ auth_mode: 'entra_oidc', sso_auto_redirect: false, sso_login_url: '/api/auth/login' })
    apiMocks.me.mockResolvedValue(devUser)
    apiMocks.jobs.mockResolvedValue({ items: [], next_cursor: null })
    apiMocks.adminLogin.mockResolvedValue({ user: adminUser })
    apiMocks.logout.mockResolvedValue({ ok: true })
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', '') }
    HTMLDialogElement.prototype.close = function () { this.removeAttribute('open') }
  })

  afterEach(cleanup)

  test('shows session check while /api/me is pending and renders SSO sign-in on 401 without anonymous fallback', async () => {
    const pending = deferred()
    apiMocks.me.mockReturnValueOnce(pending.promise)
    render(<App />)
    expect(screen.getByText('Checking enterprise session…')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Upload test logs' })).toBeNull()

    cleanup()
    apiMocks.me.mockRejectedValueOnce(Object.assign(new Error('Authentication required'), { status: 401 }))
    render(<App />)
    await screen.findByRole('heading', { name: 'Sign in to Co-Trace' })
    expect(screen.getByRole('button', { name: 'Sign in with Enterprise SSO' })).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Upload test logs' })).toBeNull()
  })

  test('auto-redirects immediately to Enterprise SSO when sso_auto_redirect is true, with loop protection', async () => {
    const replaceSpy = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, pathname: '/engineer', search: '?job=j1', replace: replaceSpy, assign: vi.fn() },
    })
    try {
      apiMocks.me.mockRejectedValue(Object.assign(new Error('Authentication required'), { status: 401 }))
      apiMocks.authConfig.mockResolvedValue({ auth_mode: 'entra_oidc', sso_auto_redirect: true, sso_login_url: '/api/auth/login' })

      render(<App />)
      await waitFor(() => expect(replaceSpy).toHaveBeenCalledWith('/api/auth/login?return_to=%2Fengineer%3Fjob%3Dj1'))

      // Second mount within cooldown must NOT loop-redirect; shows fallback sign-in screen instead.
      cleanup()
      replaceSpy.mockClear()
      render(<App />)
      await screen.findByRole('heading', { name: 'Sign in to Co-Trace' })
      expect(replaceSpy).not.toHaveBeenCalled()
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  test('displays signed-in SSO user, role badges, and hides dev Admin button in Entra OIDC mode', async () => {
    apiMocks.me.mockResolvedValue(ssoEngineer)
    render(<App />)
    await screen.findByRole('heading', { name: 'Upload test logs' })
    expect(screen.getByText('alice')).toBeTruthy()
    expect(screen.getByText('engineer')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Admin', exact: true })).toBeNull()
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeTruthy()
  })

  test('viewer role disables upload controls and shows read-only notice on Home', async () => {
    apiMocks.me.mockResolvedValue(ssoViewer)
    render(<App />)
    await screen.findByRole('heading', { name: 'Upload test logs' })
    expect(screen.getByText(/read-only access and cannot upload new batches/i)).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Select folder' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Select files or .zip' }).disabled).toBe(true)
  })

  test('401 unauthorized event during an SSO session transitions to Session expired screen', async () => {
    apiMocks.me.mockResolvedValue(ssoEngineer)
    render(<App />)
    await screen.findByRole('heading', { name: 'Upload test logs' })
    act(() => window.dispatchEvent(new CustomEvent('cotrace:unauthorized', { detail: { status: 401 } })))
    await screen.findByRole('heading', { name: 'Session expired' })
    expect(screen.getByRole('button', { name: 'Sign in with Enterprise SSO' })).toBeTruthy()
  })

  test('a bare URL opens Home instead of the previous saved tab', async () => {
    saveWorkspaceState(sessionStorage, 'shared-workspace', { tab: 'engineer', jobId: 'old-job' })
    render(<App />)
    await waitFor(() => expect(apiMocks.jobs).toHaveBeenCalled())
    expect(screen.getByRole('heading', { name: 'Upload test logs' })).toBeTruthy()
    expect(window.location.search).not.toContain('old-job')
  })

  test('an older catalog response cannot replace a newer refresh', async () => {
    const firstRequest = deferred()
    apiMocks.jobs
      .mockReturnValueOnce(firstRequest.promise)
      .mockResolvedValueOnce({
        items: [{ job_id: 'new-job', display_name: 'New batch', status: 'done', result_available: true, unit_count: 1 }],
        next_cursor: null,
      })
    render(<App />)

    fireEvent.click(await screen.findByRole('button', { name: 'Recent batches' }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await screen.findByText('New batch')

    firstRequest.resolve({
      items: [{ job_id: 'old-job', display_name: 'Old batch', status: 'done', result_available: true, unit_count: 1 }],
      next_cursor: null,
    })
    await act(() => firstRequest.promise)

    expect(screen.queryByText('Old batch')).toBeNull()
    expect(screen.getAllByText('New batch')).toHaveLength(2)
  })

  test('Admin entry and exit in dev_local retain navigation and never persist the password', async () => {
    render(<App />)
    await waitFor(() => expect(apiMocks.jobs).toHaveBeenCalled())
    fireEvent.click(screen.getByRole('button', { name: 'About', exact: true }))
    await openAdmin()
    await screen.findByRole('button', { name: 'Exit Admin' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getByRole('button', { name: 'About', exact: true }).getAttribute('aria-current')).toBe('page')
    fireEvent.click(screen.getByRole('button', { name: 'Exit Admin' }))
    await screen.findByRole('button', { name: 'Admin', exact: true })
    expect(screen.getByRole('button', { name: 'About', exact: true }).getAttribute('aria-current')).toBe('page')
    expect(apiMocks.adminLogin).toHaveBeenCalledWith({ username: 'admin', password: 'test-password' })
    expect(JSON.stringify({ ...localStorage, ...sessionStorage })).not.toContain('test-password')
  })

  test('failed Admin credentials leave regular mode and clear the password', async () => {
    apiMocks.adminLogin.mockRejectedValue(Object.assign(new Error('Invalid credentials'), { status: 401 }))
    render(<App />)
    await openAdmin()
    await screen.findByRole('alert')
    expect(screen.getByLabelText('Password').value).toBe('')
    expect(screen.queryByRole('button', { name: 'Exit Admin' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  test('failed logout reports the failure without claiming Admin ended', async () => {
    apiMocks.me.mockResolvedValue(adminUser)
    apiMocks.logout.mockRejectedValue(new Error('Offline'))
    render(<App />)
    fireEvent.click(await screen.findByRole('button', { name: 'Exit Admin' }))
    await screen.findByText(/Could not exit Admin mode/)
    expect(screen.getByRole('button', { name: 'Exit Admin' })).toBeTruthy()
  })

  test('expired Admin privileges (403) in dev_local leave the tab available', async () => {
    apiMocks.me.mockResolvedValue(adminUser)
    render(<App />)
    await screen.findByRole('button', { name: 'Exit Admin' })
    fireEvent.click(screen.getByRole('button', { name: 'About', exact: true }))
    act(() => window.dispatchEvent(new CustomEvent('cotrace:unauthorized', { detail: { status: 403 } })))
    expect(screen.getByRole('button', { name: 'Admin', exact: true })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'About', exact: true }).getAttribute('aria-current')).toBe('page')
    expect(screen.getByText(/Admin access is no longer available/)).toBeTruthy()
  })

  test('a delayed permission failure from before Admin login cannot revoke the new session', async () => {
    render(<App />)
    await openAdmin()
    await screen.findByRole('button', { name: 'Exit Admin' })

    act(() => window.dispatchEvent(new CustomEvent('cotrace:unauthorized', {
      detail: { startedAt: 0, status: 403 },
    })))

    expect(screen.getByRole('button', { name: 'Exit Admin' })).toBeTruthy()
    expect(screen.queryByText(/Admin access is no longer available/)).toBeNull()
  })

  test('Escape in Admin dialog preserves the mobile menu and returns focus', async () => {
    render(<App />)
    await waitFor(() => expect(apiMocks.jobs).toHaveBeenCalled())
    const toggle = screen.getByRole('button', { name: 'Toggle menu' })
    fireEvent.click(toggle)
    const trigger = screen.getAllByRole('button', { name: 'Admin', exact: true }).at(-1)
    trigger.focus()
    fireEvent.click(trigger)
    const dialog = screen.getByRole('dialog')
    fireEvent.keyDown(dialog, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(document.activeElement).toBe(trigger)
  })
})