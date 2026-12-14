import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { api } from './api'

const AuthContext = createContext(null)
const SSO_REDIRECT_GUARD_KEY = 'cotrace:sso_auto_redirect_at'
const SSO_SIGNED_OUT_KEY = 'cotrace:sso_signed_out'
const SSO_REDIRECT_COOLDOWN_MS = 15_000

function safeSessionGet(key) {
  try {
    return sessionStorage.getItem(key)
  } catch {
    return null
  }
}

function safeSessionSet(key, value) {
  try {
    sessionStorage.setItem(key, value)
  } catch {
    // Ignore storage unavailability.
  }
}

function safeSessionRemove(key) {
  try {
    sessionStorage.removeItem(key)
  } catch {
    // Ignore storage unavailability.
  }
}

function normalizeRoles(me) {
  if (!me) return []
  if (Array.isArray(me.roles) && me.roles.length > 0) {
    return Array.from(new Set(me.roles.map((r) => String(r).trim().toLowerCase()).filter(Boolean)))
  }
  if (me.is_admin) return ['admin']
  if (me.primary_role) return [String(me.primary_role).trim().toLowerCase()]
  return ['viewer']
}

function normalizeUser(me) {
  if (!me) return null
  const roles = normalizeRoles(me)
  const login = me.login || me.username || me.subject_id || 'user'
  const subjectId = me.subject_id || me.workspace_id || me.github_id || login
  return {
    ...me,
    login,
    username: login,
    subject_id: subjectId,
    workspace_id: subjectId,
    roles,
    is_admin: Boolean(me.is_admin || roles.includes('admin')),
    auth_method: me.auth_method || 'dev_local',
  }
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null)
  const [checking, setChecking] = useState(true)
  const [redirectingToSso, setRedirectingToSso] = useState(false)
  const [sessionExpired, setSessionExpired] = useState(false)
  const [authError, setAuthError] = useState('')
  const [notice, setNotice] = useState('')
  const generation = useRef(0)
  const userRef = useRef(null)
  const authGrantedAt = useRef(Number.NEGATIVE_INFINITY)

  const updateUser = useCallback((nextUser) => {
    const normalized = normalizeUser(nextUser)
    userRef.current = normalized
    setUser(normalized)
  }, [])

  const signInWithSso = useCallback(() => {
    safeSessionRemove(SSO_SIGNED_OUT_KEY)
    const returnTo = `${window.location.pathname || '/'}${window.location.search || ''}`
    window.location.assign(api.loginUrl(returnTo))
  }, [])

  const fetchSession = useCallback(async ({ isRetry = false, allowAutoRedirect = false } = {}) => {
    const current = ++generation.current
    if (isRetry) {
      setChecking(true)
      setAuthError('')
    }
    try {
      const me = await api.me({ authOptional: true })
      if (current !== generation.current) return null
      authGrantedAt.current = performance.now()
      safeSessionRemove(SSO_REDIRECT_GUARD_KEY)
      safeSessionRemove(SSO_SIGNED_OUT_KEY)
      const normalized = normalizeUser(me)
      userRef.current = normalized
      setUser(normalized)
      setRedirectingToSso(false)
      setSessionExpired(false)
      setAuthError('')
      return normalized
    } catch (error) {
      if (current !== generation.current) return null
      const hadSession = Boolean(userRef.current)
      userRef.current = null
      setUser(null)

      if (allowAutoRedirect && !hadSession && error?.status === 401 && safeSessionGet(SSO_SIGNED_OUT_KEY) !== '1') {
        const lastAttempt = Number(safeSessionGet(SSO_REDIRECT_GUARD_KEY) || 0)
        const withinCooldown = Number.isFinite(lastAttempt) && lastAttempt > 0 && (Date.now() - lastAttempt) < SSO_REDIRECT_COOLDOWN_MS
        if (!withinCooldown && typeof api.authConfig === 'function') {
          try {
            const cfg = await api.authConfig()
            if (current !== generation.current) return null
            if (cfg?.sso_auto_redirect) {
              safeSessionSet(SSO_REDIRECT_GUARD_KEY, String(Date.now()))
              setRedirectingToSso(true)
              const returnTo = `${window.location.pathname || '/'}${window.location.search || ''}`
              window.location.replace(api.loginUrl(returnTo))
              return null
            }
          } catch {
            // Fall through to manual sign-in screen if auth config check fails.
          }
        }
      }

      setRedirectingToSso(false)
      setSessionExpired(hadSession && error?.status === 401)
      setAuthError(
        hadSession && error?.status === 401
          ? 'Your session has expired. Sign in again to continue.'
          : 'Authenticate with your enterprise account to access manufacturing test logs and diagnoses.',
      )
      return null
    } finally {
      if (current === generation.current) setChecking(false)
    }
  }, [])

  useEffect(() => {
    fetchSession({ allowAutoRedirect: true })
    return () => {
      generation.current += 1
    }
  }, [fetchSession])

  useEffect(() => {
    const onUnauthorized = (event) => {
      const requestStartedAt = event.detail?.startedAt
      if (Number.isFinite(requestStartedAt) && requestStartedAt < authGrantedAt.current) return
      const status = event.detail?.status
      const currentUser = userRef.current
      if (!currentUser) return
      generation.current += 1
      if (currentUser.auth_method === 'admin_shared' && status === 403) {
        updateUser({
          ...currentUser,
          is_admin: false,
          roles: ['engineer', 'stakeholder', 'viewer'],
          auth_method: 'dev_local',
        })
        setNotice('Admin access is no longer available. Open Admin to sign in again.')
        return
      }
      updateUser(null)
      setSessionExpired(true)
      setAuthError('Your session has expired. Sign in again to continue.')
      setNotice('Your session has expired. Sign in again to continue.')
    }
    window.addEventListener('cotrace:unauthorized', onUnauthorized)
    return () => window.removeEventListener('cotrace:unauthorized', onUnauthorized)
  }, [updateUser])

  const adminLogin = async (username, password) => {
    const current = ++generation.current
    const res = await api.adminLogin({ username, password })
    if (current !== generation.current) return null
    authGrantedAt.current = performance.now()
    const normalized = normalizeUser(res.user)
    userRef.current = normalized
    setUser(normalized)
    setSessionExpired(false)
    setAuthError('')
    setNotice('')
    return normalized
  }

  const logout = async () => {
    const current = ++generation.current
    const prevMethod = userRef.current?.auth_method
    await api.logout()
    if (current !== generation.current) return
    setNotice('')
    if (prevMethod === 'admin_shared' || prevMethod === 'dev_local') {
      await fetchSession({ isRetry: true })
      return
    }
    safeSessionSet(SSO_SIGNED_OUT_KEY, '1')
    updateUser(null)
    setSessionExpired(false)
    setAuthError('You have signed out.')
  }

  const roles = useMemo(() => user?.roles || [], [user])
  const hasRole = useCallback((role) => roles.includes(String(role).toLowerCase()), [roles])
  const hasAnyRole = useCallback(
    (...allowed) => allowed.some((r) => roles.includes(String(r).toLowerCase())),
    [roles],
  )

  const value = useMemo(() => {
    const isAdmin = hasRole('admin')
    const canMutateEngineer = hasAnyRole('engineer', 'admin')
    const canCurateKnowledge = hasAnyRole('curator', 'admin')
    const canPurgeCache = hasAnyRole('curator', 'admin')
    return {
      user,
      roles,
      hasRole,
      hasAnyRole,
      workspaceId: user?.subject_id || null,
      adminLogin,
      logout,
      signInWithSso,
      retryAuth: () => fetchSession({ isRetry: true, allowAutoRedirect: false }),
      checking,
      redirectingToSso,
      sessionExpired,
      authError,
      isAuthed: !!user,
      isAdmin,
      canUpload: canMutateEngineer,
      canMutateEngineer,
      canExportDebugPacket: canMutateEngineer,
      canViewComparison: hasAnyRole('stakeholder', 'engineer', 'admin'),
      canCurateKnowledge,
      canPurgeCache,
      canDeleteKnowledgePack: isAdmin,
      canUseDevAdminLogin: user?.auth_method === 'dev_local' || user?.auth_method === 'admin_shared',
      notice,
      clearNotice: () => setNotice(''),
    }
  }, [user, roles, hasRole, hasAnyRole, checking, redirectingToSso, sessionExpired, authError, notice, fetchSession, signInWithSso])

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  return useContext(AuthContext)
}
