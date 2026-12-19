import axios from 'axios';
import { resolveApiUrl } from '../utils/apiUrl';
import {
  buildWebSocketUrl,
  extractCsrfTokenFromResponse,
  getCookieValue,
} from '../utils/authCookieHelpers';
import {
  disposeAllManagedWebSockets,
  notifyWsBackendReachable,
  safeCloseSocket,
  subscribeToManagedWebSocket,
} from '../utils/wsConnectionManager';

export { resolveApiUrl, buildWebSocketUrl };

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000/api/v1';

export const MEMBERSHIP_REVOCATION_CODES = new Set([
  'membership_suspended',
  'membership_revoked',
  'membership_pending',
  'invitation_pending',
  'organization_required',
]);

export const AUTH_SYNC_CHANNEL = 'lw_auth_sync';

const CSRF_EXEMPT_PATHS = [
  '/auth/login',
  '/auth/register',
  '/auth/forgot-password',
  '/auth/reset-password',
  '/auth/verify-email',
  '/auth/request-verification',
  '/auth/google/start',
  '/auth/google/link/confirm',
];

let lastRevocationDispatchAt = 0;
let inMemoryUser = null;
let inMemoryCsrfToken = null;
let inFlightMePromise = null;
let inFlightRefreshPromise = null;
let inFlightCsrfPromise = null;
let lastCrossTabRefreshAt = 0;
let lastMeFetchedAt = 0;
let sessionConfirmedLoggedOutAt = 0;

function syncCsrfFromResponse(response) {
  const token = extractCsrfTokenFromResponse(response);
  if (token) {
    inMemoryCsrfToken = token;
  }
  return token;
}

function isCsrfExemptPath(url = '') {
  return CSRF_EXEMPT_PATHS.some((path) => url.includes(path));
}

function dispatchAuthSessionExpired() {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent('auth-session-expired'));
  }
}

function broadcastAuthEvent(eventPayload) {
  if (typeof BroadcastChannel === 'undefined') return;
  try {
    const ch = new BroadcastChannel(AUTH_SYNC_CHANNEL);
    ch.postMessage(eventPayload);
    ch.close();
  } catch {
    // ignore BroadcastChannel failures in restricted contexts
  }
}

if (typeof BroadcastChannel !== 'undefined') {
  try {
    const syncChannel = new BroadcastChannel(AUTH_SYNC_CHANNEL);
    syncChannel.onmessage = (msg) => {
      const data = msg?.data;
      if (data?.type === 'refreshed' && typeof data.ts === 'number') {
        lastCrossTabRefreshAt = Math.max(lastCrossTabRefreshAt, data.ts);
        sessionConfirmedLoggedOutAt = 0;
        if (typeof data.csrfToken === 'string' && data.csrfToken) {
          inMemoryCsrfToken = data.csrfToken;
        }
      } else if (data?.type === 'logged_out') {
        clearWorkspaceAuthCache();
        dispatchAuthSessionExpired();
      }
    };
  } catch {
    // ignore BroadcastChannel initialization errors
  }
}

export const clearWorkspaceAuthCache = () => {
  inFlightMePromise = null;
  inFlightCsrfPromise = null;
  inMemoryUser = null;
  inMemoryCsrfToken = null;
  lastMeFetchedAt = 0;
  disposeAllManagedWebSockets('Session ended');
  if (typeof window !== 'undefined') {
    try {
      localStorage.removeItem('access_token');
      localStorage.removeItem('refresh_token');
      localStorage.removeItem('user');
    } catch {}
  }
};

export const notifyWorkspaceAccessRevoked = (payload = {}) => {
  clearWorkspaceAuthCache();
  if (typeof window === 'undefined') return;
  const now = Date.now();
  if (now - lastRevocationDispatchAt < 1000) {
    return;
  }
  lastRevocationDispatchAt = now;
  window.dispatchEvent(new CustomEvent('workspace-access-revoked', { detail: payload }));
};

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
  },
  timeout: 25000,
});

apiClient.interceptors.request.use(
  async (config) => {
    const method = (config.method || 'get').toLowerCase();
    const url = String(config.url || '');
    if (!['get', 'head', 'options', 'trace'].includes(method) && !isCsrfExemptPath(url)) {
      let csrfToken = inMemoryCsrfToken || getCookieValue('lw_csrf_token');
      if (!csrfToken) {
        csrfToken = await authService.bootstrapCsrf();
      }
      if (csrfToken) {
        config.headers['X-CSRF-Token'] = csrfToken;
      }
    }
    return config;
  },
  (error) => Promise.reject(error)
);

apiClient.interceptors.response.use(
  (response) => {
    syncCsrfFromResponse(response);
    notifyWsBackendReachable();
    return response;
  },
  async (error) => {
    const originalRequest = error.config;
    const respCode =
      error.response?.data?.error?.code || error.response?.data?.detail?.code || null;

    if (
      error.response &&
      error.response.status === 403 &&
      respCode === 'csrf_validation_failed' &&
      originalRequest &&
      !originalRequest._csrfRetry &&
      !isCsrfExemptPath(String(originalRequest.url || ''))
    ) {
      originalRequest._csrfRetry = true;
      const refreshedCsrf = await authService.bootstrapCsrf({ force: true });
      if (refreshedCsrf) {
        originalRequest.headers = originalRequest.headers || {};
        originalRequest.headers['X-CSRF-Token'] = refreshedCsrf;
        return apiClient(originalRequest);
      }
    }

    if (
      error.response &&
      error.response.status === 401 &&
      originalRequest &&
      !originalRequest._retry &&
      sessionConfirmedLoggedOutAt === 0 &&
      !originalRequest.url?.includes('/auth/login') &&
      !originalRequest.url?.includes('/auth/refresh-token') &&
      !originalRequest.url?.includes('/auth/logout') &&
      !originalRequest.url?.includes('/auth/csrf')
    ) {
      originalRequest._retry = true;
      try {
        await authService.refreshToken();
        return apiClient(originalRequest);
      } catch (refreshError) {
        const refreshStatus = refreshError?.response?.status || refreshError?.status;
        if (refreshStatus === 401 || refreshStatus === 403 || refreshStatus === 422) {
          clearWorkspaceAuthCache();
          dispatchAuthSessionExpired();
        }
        return Promise.reject(refreshError);
      }
    }

    const status = error.response?.status;
    const data = error.response?.data;
    const retryAfterHeader =
      error.response?.headers?.['retry-after'] || error.response?.headers?.['Retry-After'];
    const retryAfter = retryAfterHeader ? parseInt(retryAfterHeader, 10) || retryAfterHeader : null;

    let errorCode = null;
    if (data?.error && typeof data.error === 'object' && data.error.code) {
      errorCode = data.error.code;
    } else if (data?.detail && typeof data.detail === 'object' && data.detail.code) {
      errorCode = data.detail.code;
    } else if (typeof data?.code === 'string') {
      errorCode = data.code;
    } else if (typeof data?.error === 'string') {
      errorCode = data.error;
    }

    let cause = 'unknown';
    if (!error.response) {
      cause = 'network';
      errorCode = errorCode || (error.code === 'ECONNABORTED' ? 'timeout' : 'network_error');
    } else if (status === 401) {
      cause = '401';
      errorCode = errorCode || 'unauthorized';
    } else if (status === 403) {
      cause = '403';
      errorCode = errorCode || 'forbidden';
    } else if (status === 404) {
      cause = '404';
      errorCode = errorCode || 'not_found';
    } else if (status === 422) {
      cause = '422';
      errorCode = errorCode || 'validation_error';
    } else if (status === 429) {
      cause = '429';
      errorCode = errorCode || 'rate_limited';
    } else if (status >= 500 && status <= 599) {
      cause = '5xx';
      errorCode = errorCode || (status === 503 ? 'service_unavailable' : 'server_error');
    }

    error.errorCode = errorCode;
    error.cause = cause;
    if (retryAfter !== null) {
      error.retryAfter = retryAfter;
    }

    if (
      status === 409 &&
      errorCode === 'TICKET_ACKNOWLEDGMENT_REQUIRED' &&
      typeof window !== 'undefined'
    ) {
      const ackTicketId =
        data?.detail?.ticket_id || data?.error?.ticket_id || null;
      window.dispatchEvent(
        new CustomEvent('mandatory-ack-revalidate', {
          detail: { code: errorCode, ticketId: ackTicketId },
        })
      );
    }

    // Clear cached workspace data and notify AuthContext + WebSockets when membership/org access is revoked
    if (status === 403 && MEMBERSHIP_REVOCATION_CODES.has(errorCode)) {
      const activeOrgs =
        data?.detail?.active_organizations ||
        data?.error?.active_organizations ||
        [];
      const message =
        data?.detail?.message ||
        data?.error?.message ||
        'Your access to this workspace is no longer active.';

      notifyWorkspaceAccessRevoked({
        code: errorCode,
        message,
        activeOrganizations: activeOrgs,
      });

      if (
        errorCode === 'organization_required' &&
        typeof window !== 'undefined' &&
        !window.location.pathname.startsWith('/onboarding') &&
        !window.location.pathname.startsWith('/auth')
      ) {
        window.location.assign('/onboarding');
      }
    }

    return Promise.reject(error);
  }
);

/**
 * Shared API Error Helper
 * Maps HTTP and network errors to consistent user-facing error messages:
 * - Network / Timeout: 'Cannot reach the server' / 'The server took too long to respond. Please retry.'
 * - 401: 'Authentication required. Please sign in.'
 * - 403: 'Access denied.' or detail message
 * - 404: 'The requested resource was not found.'
 * - 422: 'The filter is not valid'
 * - 429: 'Too many requests. Please wait a moment and try again.' (includes Retry-After when available)
 * - 5xx: 'An unexpected server error occurred. Please retry.' (503: 'Service temporarily unavailable. Please retry.')
 */
export const getApiErrorMessage = (error, defaultMessage = 'An unexpected error occurred.') => {
  if (!error) return defaultMessage;

  // Timeout error: ECONNABORTED or message contains timeout
  if (
    error.code === 'ECONNABORTED' ||
    (typeof error.message === 'string' && error.message.toLowerCase().includes('timeout'))
  ) {
    return 'The server took too long to respond. Please retry.';
  }

  // Failed connection: no response from server, network down, or connection error
  if (!error.response) {
    return 'Cannot reach the server';
  }

  const statusCode = error.response.status;

  if (statusCode === 422) {
    const detail = error.response.data?.detail;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
    if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg;
    return 'The filter is not valid';
  }

  if (statusCode === 429) {
    const retryAfter = error.retryAfter || error.response?.headers?.['retry-after'];
    if (retryAfter) {
      return `Too many requests. Please wait ${retryAfter} second${retryAfter === 1 ? '' : 's'} and try again.`;
    }
    return 'Too many requests. Please wait a moment and try again.';
  }

  if (statusCode >= 500 && statusCode <= 599) {
    if (statusCode === 503) {
      const detail = error.response.data?.detail;
      if (error.errorCode === 'email_delivery_unavailable' || error.errorCode === 'service_unavailable') {
        if (typeof detail === 'string' && detail.trim()) return detail.trim();
        if (detail && typeof detail === 'object' && detail.message) return detail.message;
        if (error.response.data?.error?.message) return error.response.data.error.message;
      }
      return 'Service temporarily unavailable. Please retry.';
    }
    return 'An unexpected server error occurred. Please retry.';
  }

  if (statusCode === 401) {
    const detail = error.response.data?.detail;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
    return 'Authentication required. Please sign in.';
  }

  if (statusCode === 403) {
    const detail = error.response.data?.detail;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
    if (detail && typeof detail === 'object' && detail.message) return detail.message;
    if (error.response.data?.error?.message) return error.response.data.error.message;
    return 'Access denied. You do not have permission to perform this action.';
  }

  if (statusCode === 404) {
    const detail = error.response.data?.detail;
    if (typeof detail === 'string' && detail.trim()) return detail.trim();
    return 'The requested resource was not found.';
  }

  if (error.response.data?.error?.message) {
    return error.response.data.error.message;
  }

  const detail = error.response.data?.detail;
  if (typeof detail === 'string' && detail.trim()) {
    return detail.trim();
  }
  if (detail && typeof detail === 'object' && detail.message) {
    return detail.message;
  }

  return error.message || defaultMessage;
};

/**
 * Exposes full parsed error object to callers (cause, code, status, message, retryAfter).
 */
export const parseApiError = (error) => {
  if (!error) {
    return {
      cause: 'unknown',
      code: null,
      status: null,
      message: 'An unexpected error occurred.',
      retryAfter: null,
    };
  }

  const status = error.response?.status || null;
  const retryAfter =
    error.retryAfter ||
    (error.response?.headers?.['retry-after']
      ? parseInt(error.response.headers['retry-after'], 10) || error.response.headers['retry-after']
      : null);

  return {
    cause: error.cause || (!error.response ? 'network' : String(status)),
    code: error.errorCode || error.code || null,
    status,
    message: getApiErrorMessage(error),
    retryAfter,
  };
};

// Fallback user context
export const DEFAULT_USER = {
  id: '',
  full_name: '',
  email: '',
  role: 'member',
  department: '',
  presence: 'ONLINE',
  onboarding_completed: true,
  avatar_url: '',
};

// Authentication & Profile Services (HttpOnly Cookie + In-Memory CSRF)
export const authService = {
  setCurrentUserCache: (user) => {
    inMemoryUser = user || null;
    if (user?.id) {
      sessionConfirmedLoggedOutAt = 0;
      lastMeFetchedAt = Date.now();
    } else {
      lastMeFetchedAt = 0;
    }
  },
  getCsrfTokenSync: () => inMemoryCsrfToken || getCookieValue('lw_csrf_token'),
  bootstrapCsrf: async ({ force = false, throwOnTransientError = false } = {}) => {
    if (!force && inMemoryCsrfToken) {
      return inMemoryCsrfToken;
    }
    if (!force && inFlightCsrfPromise) {
      return inFlightCsrfPromise;
    }

    const promise = axios
      .get(`${API_BASE_URL}/auth/csrf`, {
        withCredentials: true,
        timeout: 25000,
      })
      .then((response) => syncCsrfFromResponse(response))
      .catch((err) => {
        const status = err?.response?.status;
        const isTransient = !err?.response || (status >= 500 && status <= 599);
        if (isTransient && throwOnTransientError) {
          throw err;
        }
        if (!isTransient) {
          inMemoryCsrfToken = null;
        }
        return null;
      })
      .finally(() => {
        if (inFlightCsrfPromise === promise) {
          inFlightCsrfPromise = null;
        }
      });

    inFlightCsrfPromise = promise;
    return promise;
  },
  login: async (credentials) => {
    inFlightMePromise = null;
    inFlightCsrfPromise = null;
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/login', credentials);
    syncCsrfFromResponse(response);
    if (response.data?.user) {
      inMemoryUser = response.data.user;
      lastMeFetchedAt = Date.now();
    }
    clearWorkspaceAuthCachePreserveMemory();
    return response.data;
  },
  refreshToken: async () => {
    if (inFlightRefreshPromise) {
      return inFlightRefreshPromise;
    }

    const executeRefresh = async () => {
      const startedAt = Date.now();
      if (startedAt - lastCrossTabRefreshAt < 2000 && (inMemoryCsrfToken || getCookieValue('lw_csrf_token'))) {
        return { coordinated: true, user: inMemoryUser };
      }

      let csrfToken = inMemoryCsrfToken || getCookieValue('lw_csrf_token');
      if (!csrfToken) {
        csrfToken = await authService.bootstrapCsrf({ force: true, throwOnTransientError: true });
      }
      if (!csrfToken) {
        const hadUser = Boolean(inMemoryUser?.id);
        sessionConfirmedLoggedOutAt = Date.now();
        clearWorkspaceAuthCache();
        if (hadUser) {
          broadcastAuthEvent({ type: 'logged_out', ts: Date.now() });
        }
        dispatchAuthSessionExpired();
        const unauthErr = new Error('Missing or expired authentication session.');
        unauthErr.status = 401;
        unauthErr.cause = '401';
        throw unauthErr;
      }

      try {
        const response = await axios.post(
          `${API_BASE_URL}/auth/refresh-token`,
          undefined,
          {
            withCredentials: true,
            timeout: 25000,
            headers: { 'X-CSRF-Token': csrfToken },
          }
        );
        syncCsrfFromResponse(response);
        sessionConfirmedLoggedOutAt = 0;
        if (response.data?.user) {
          inMemoryUser = response.data.user;
          lastMeFetchedAt = Date.now();
        }
        const completedAt = Date.now();
        lastCrossTabRefreshAt = completedAt;
        broadcastAuthEvent({
          type: 'refreshed',
          ts: completedAt,
          csrfToken: inMemoryCsrfToken,
        });
        return response.data;
      } catch (err) {
        const errStatus = err?.response?.status || err?.status;
        if (errStatus === 401 || errStatus === 403 || errStatus === 422) {
          sessionConfirmedLoggedOutAt = Date.now();
          clearWorkspaceAuthCache();
          broadcastAuthEvent({ type: 'logged_out', ts: Date.now() });
          dispatchAuthSessionExpired();
        }
        throw err;
      }
    };

    const runWithLock = async () => {
      if (typeof navigator !== 'undefined' && navigator.locks?.request) {
        return navigator.locks.request('lw_auth_refresh_lock', async () => executeRefresh());
      }
      return executeRefresh();
    };

    inFlightRefreshPromise = runWithLock().finally(() => {
      inFlightRefreshPromise = null;
    });
    return inFlightRefreshPromise;
  },
  register: async (userData) => {
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/register', userData);
    return response.data;
  },
  forgotPassword: async (email) => {
    const response = await apiClient.post('/auth/forgot-password', { email });
    return response.data;
  },
  resetPassword: async (token, newPassword) => {
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/reset-password', {
      token,
      new_password: newPassword,
    });
    return response.data;
  },
  verifyEmail: async (token) => {
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/verify-email', { token });
    return response.data;
  },
  resendVerification: async () => {
    const response = await apiClient.post('/auth/resend-verification');
    return response.data;
  },
  requestVerification: async (email) => {
    const response = await apiClient.post('/auth/request-verification', { email });
    return response.data;
  },
  getAuthProviders: async () => {
    const response = await apiClient.get('/auth/providers');
    return response.data;
  },
  startGoogleAuth: async ({
    intent = 'login',
    redirect = null,
    accept_terms = false,
    acknowledge_privacy = false,
    terms_version = null,
    privacy_version = null,
    terms_policy_id = null,
    privacy_policy_id = null,
  } = {}) => {
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/google/start', {
      intent,
      redirect,
      accept_terms: Boolean(accept_terms),
      acknowledge_privacy: Boolean(acknowledge_privacy),
      terms_version,
      privacy_version,
      terms_policy_id,
      privacy_policy_id,
    });
    return response.data;
  },
  startGoogleAccountLink: async () => {
    const response = await apiClient.post('/auth/google/link/start');
    return response.data;
  },
  confirmGoogleAccountLink: async ({ challenge, password }) => {
    sessionConfirmedLoggedOutAt = 0;
    const response = await apiClient.post('/auth/google/link/confirm', {
      challenge,
      password,
    });
    syncCsrfFromResponse(response);
    if (response.data?.user) {
      inMemoryUser = response.data.user;
      lastMeFetchedAt = Date.now();
    }
    clearWorkspaceAuthCachePreserveMemory();
    return response.data;
  },
  getMe: async (options = {}) => {
    if (options?.force) {
      inFlightMePromise = null;
      inMemoryUser = null;
      lastMeFetchedAt = 0;
      sessionConfirmedLoggedOutAt = 0;
    }
    if (inFlightMePromise) {
      return inFlightMePromise;
    }
    inFlightMePromise = apiClient
      .get('/auth/me')
      .then((response) => {
        if (response.data) {
          inMemoryUser = response.data;
          lastMeFetchedAt = Date.now();
          sessionConfirmedLoggedOutAt = 0;
        }
        return response.data;
      })
      .finally(() => {
        inFlightMePromise = null;
      });
    return inFlightMePromise;
  },
  getCurrentUserSync: () => {
    return inMemoryUser || DEFAULT_USER;
  },
  getCurrentUser: async (options = {}) => {
    if (!options?.force && inMemoryUser?.id && Date.now() - lastMeFetchedAt < 1500) {
      return inMemoryUser;
    }
    try {
      let data;
      try {
        data = await authService.getMe(options);
      } catch (err) {
        const statusCode = err?.response?.status || err?.status;
        if (statusCode === 404) {
          try {
            const response = await apiClient.get('/members/me');
            data = response.data;
          } catch (memberErr) {
            if ((memberErr?.response?.status || memberErr?.status) === 404) {
              const response = await apiClient.get('/users/me');
              data = response.data;
            } else {
              throw memberErr;
            }
          }
        } else {
          throw err;
        }
      }
      if (data) {
        inMemoryUser = data;
        lastMeFetchedAt = Date.now();
        sessionConfirmedLoggedOutAt = 0;
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth-user-updated', { detail: data }));
        }
        return data;
      }
      return authService.getCurrentUserSync();
    } catch {
      return authService.getCurrentUserSync();
    }
  },
  completeOnboarding: async () => {
    const response = await apiClient.post('/auth/onboarding/complete');
    await authService.getCurrentUser();
    return response.data;
  },
  updatePresence: async (presence) => {
    try {
      const response = await apiClient.patch('/users/me/presence', { presence });
      return response.data;
    } catch {
      return { presence };
    }
  },
  logout: async () => {
    inFlightMePromise = null;
    inMemoryUser = null;
    sessionConfirmedLoggedOutAt = Date.now();
    try {
      await apiClient.post('/auth/logout');
    } catch {
      // Ignore network/401 errors during local teardown
    } finally {
      clearWorkspaceAuthCache();
      broadcastAuthEvent({ type: 'logged_out', ts: Date.now() });
      dispatchAuthSessionExpired();
    }
  },
  logoutAll: async () => {
    inFlightMePromise = null;
    inMemoryUser = null;
    sessionConfirmedLoggedOutAt = Date.now();
    try {
      await apiClient.post('/auth/logout-all');
    } finally {
      clearWorkspaceAuthCache();
      broadcastAuthEvent({ type: 'logged_out', ts: Date.now() });
      dispatchAuthSessionExpired();
    }
  },
  listSessions: async () => {
    const response = await apiClient.get('/auth/sessions');
    return response.data;
  },
  revokeSession: async (sessionId) => {
    const response = await apiClient.delete(`/auth/sessions/${encodeURIComponent(sessionId)}`);
    return response.data;
  },
  switchOrganization: async (organizationId) => {
    inFlightMePromise = null;
    const response = await apiClient.post('/auth/switch-organization', {
      organization_id: organizationId,
    });
    if (response.data?.user) {
      disposeAllManagedWebSockets('Organization switched');
      inMemoryUser = response.data.user;
      lastMeFetchedAt = Date.now();
      sessionConfirmedLoggedOutAt = 0;
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('auth-user-updated', { detail: response.data.user }));
      }
    }
    return response.data;
  },
};

function clearWorkspaceAuthCachePreserveMemory() {
  if (typeof window === 'undefined') return;
  try {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    localStorage.removeItem('user');
  } catch {}
}

// Global Search Services
export const searchService = {
  search: async (query, category = 'all', options = {}) => {
    const { page = 1, limit = 20, signal } = options;
    const response = await apiClient.get('/search', {
      params: { q: query, type: category, category, page, limit },
      signal,
    });
    return response.data;
  },
  getRecentSearches: async () => {
    try {
      const response = await apiClient.get('/search/recent');
      return Array.isArray(response.data) ? response.data : [];
    } catch {
      return [];
    }
  },
  saveRecentSearch: async (query) => {
    try {
      const response = await apiClient.post('/search/recent', { query });
      return response.data;
    } catch {
      return null;
    }
  },
  clearRecentSearches: async (query) => {
    try {
      const response = await apiClient.delete('/search/recent', {
        params: query ? { query } : undefined,
      });
      return response.data;
    } catch {
      return null;
    }
  },
};

// Organization Services
export const organizationService = {
  getCurrent: async () => {
    try {
      const response = await apiClient.get('/settings/workspace');
      return response.data;
    } catch {
      return null;
    }
  },
  createOrganization: async (data) => {
    const payload = {
      name: data.name ? data.name.trim() : '',
      industry: data.industry && data.industry.trim() ? data.industry.trim() : null,
      industry_other: data.industry_other && data.industry_other.trim() ? data.industry_other.trim() : null,
      size_range: data.size_range && data.size_range.trim() ? data.size_range.trim() : null,
      logo_path: data.logo_path && data.logo_path.trim() ? data.logo_path.trim() : null,
      plan: data.plan || null,
    };
    const response = await apiClient.post('/organizations', payload);
    return response.data;
  },
  lookupJoinCode: async (code) => {
    const payload = typeof code === 'string' ? { code: code.trim().toUpperCase() } : code;
    const response = await apiClient.post('/organizations/join/lookup', payload);
    return response.data;
  },
  requestJoin: async (payloadOrCode, message) => {
    const payload =
      typeof payloadOrCode === 'string'
        ? { code: payloadOrCode.trim().toUpperCase(), ...(message ? { message: message.trim() } : {}) }
        : payloadOrCode;
    const response = await apiClient.post('/organizations/join', payload);
    return response.data;
  },
  myJoinRequests: async () => {
    const response = await apiClient.get('/organizations/join-requests/mine');
    return response.data;
  },
  cancelJoinRequest: async (requestId) => {
    const response = await apiClient.post(`/organizations/join-requests/${requestId}/cancel`);
    return response.data;
  },
  listJoinRequests: async (organizationId, status, page = 1, pageSize = 20) => {
    const params = { page, page_size: pageSize };
    if (status) {
      params.status = String(status).toLowerCase().trim();
    }
    const response = await apiClient.get(`/organizations/${organizationId}/join-requests`, { params });
    return response.data;
  },
  approveJoinRequest: async (organizationId, requestId) => {
    const response = await apiClient.post(
      `/organizations/${organizationId}/join-requests/${requestId}/approve`
    );
    return response.data;
  },
  rejectJoinRequest: async (organizationId, requestId, reason) => {
    let payload = {};
    if (typeof reason === 'string') {
      if (reason.trim()) payload = { decision_reason: reason.trim() };
    } else if (reason && typeof reason === 'object') {
      payload = reason;
    }
    const response = await apiClient.post(
      `/organizations/${organizationId}/join-requests/${requestId}/reject`,
      payload
    );
    return response.data;
  },
  generateJoinCode: async (organizationId, options = {}) => {
    const response = await apiClient.post(`/organizations/${organizationId}/join-code`, options);
    return response.data;
  },
  revokeJoinCode: async (organizationId) => {
    const response = await apiClient.delete(`/organizations/${organizationId}/join-code`);
    return response.data;
  },
};

// Dashboard Services
const ensurePlainObject = (data, endpoint) => {
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error(`Invalid response payload from ${endpoint}`);
  }
  return data;
};

const ensureArray = (data, endpoint) => {
  if (!Array.isArray(data)) {
    throw new Error(`Invalid array response payload from ${endpoint}`);
  }
  return data;
};

export const dashboardService = {
  getFilters: async (config = {}) => {
    const response = await apiClient.get('/dashboard/filters', config);
    return ensurePlainObject(response.data, '/dashboard/filters');
  },
  getMetrics: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/metrics', { params, ...config });
    return ensurePlainObject(response.data, '/dashboard/metrics');
  },
  getTasksBreakdown: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/tasks-breakdown', { params, ...config });
    return ensurePlainObject(response.data, '/dashboard/tasks-breakdown');
  },
  getTicketsSeverity: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/tickets-severity', { params, ...config });
    return ensurePlainObject(response.data, '/dashboard/tickets-severity');
  },
  getSlaPerformance: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/sla-performance', { params, ...config });
    return ensurePlainObject(response.data, '/dashboard/sla-performance');
  },
  getProjectProgress: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/project-progress', { params, ...config });
    return ensureArray(response.data, '/dashboard/project-progress');
  },
  getTeamWorkload: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/team-workload', { params, ...config });
    return ensureArray(response.data, '/dashboard/team-workload');
  },
  getPriorityTickets: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/priority-tickets', { params, ...config });
    return ensureArray(response.data, '/dashboard/priority-tickets');
  },
  getActivityTimeline: async (params = {}, config = {}) => {
    const response = await apiClient.get('/dashboard/activity-timeline', { params, ...config });
    return ensureArray(response.data, '/dashboard/activity-timeline');
  },
  exportSummary: async (params = {}, format = 'csv') => {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    const response = await apiClient.get('/dashboard/export', {
      params: { ...params, format, tz },
      responseType: 'blob',
    });
    const disposition = response.headers ? response.headers['content-disposition'] : null;
    let filename = `workspace-summary-${new Date().toISOString().slice(0, 10)}.${format}`;
    if (disposition && disposition.includes('filename=')) {
      const match = disposition.match(/filename=["']?([^"';]+)["']?/);
      if (match && match[1]) {
        filename = match[1].trim();
      }
    }
    const blob = new Blob([response.data], {
      type: format === 'pdf' ? 'application/pdf' : 'text/csv;charset=utf-8;',
    });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', filename);
    document.body.appendChild(link);
    link.click();
    link.parentNode.removeChild(link);
    window.URL.revokeObjectURL(url);
    return true;
  },
};

// WebSocket Lifecycle Helpers (cookie-authenticated; URL building delegated to authCookieHelpers)
export const safeCloseWebSocket = (ws) => {
  safeCloseSocket(ws);
};

export const refreshAuthSessionForWebSocket = async () => {
  try {
    await authService.refreshToken();
    return Boolean(inMemoryUser?.id);
  } catch {
    return false;
  }
};

export const connectDashboardWebSocket = (onMessage, onError, onStatusChange) => {
  const fullWsUrl = buildWebSocketUrl('/api/v1/dashboard/ws');
  const orgScope = inMemoryUser?.organization_id || 'default';
  return subscribeToManagedWebSocket({
    channelKey: `dashboard:${fullWsUrl}:${orgScope}`,
    url: fullWsUrl,
    isSessionActive: () => Boolean(inMemoryUser?.id),
    maxRetries: 5,
    baseDelayMs: 1000,
    maxDelayMs: 30000,
    jitterRatio: 0.25,
    heartbeatIntervalMs: 30000,
    statusMap: { connected: 'connected', reconnecting: 'reconnecting', offline: 'offline' },
    returnMode: 'controller',
    onMessage,
    onError,
    onStatusChange,
    refreshAuth: refreshAuthSessionForWebSocket,
    onRevoked: notifyWorkspaceAccessRevoked,
  });
};

// ---------------------------------------------------------------------------
// Notification Services — Batch 2
// ---------------------------------------------------------------------------
export const notificationService = {
  list: async (params = {}) => {
    const response = await apiClient.get('/notifications', { params });
    return response.data;
  },
  getUnreadCount: async () => {
    const response = await apiClient.get('/notifications/unread-count');
    return response.data;
  },
  getInboxCount: async () => {
    const response = await apiClient.get('/notifications/inbox-count');
    return response.data?.inbox_count || 0;
  },
  markRead: async (notificationId) => {
    const response = await apiClient.patch(`/notifications/${notificationId}/read`);
    return response.data;
  },
  markAllRead: async () => {
    const response = await apiClient.patch('/notifications/read-all');
    return response.data;
  },
};

export const connectNotificationsWebSocket = (onMessage, onError, onStatusChange) => {
  const wsUrl = buildWebSocketUrl('/api/v1/notifications/ws');
  const orgScope = inMemoryUser?.organization_id || 'default';
  return subscribeToManagedWebSocket({
    channelKey: `notifications:${wsUrl}:${orgScope}`,
    url: wsUrl,
    isSessionActive: () => Boolean(inMemoryUser?.id),
    maxRetries: 5,
    baseDelayMs: 1000,
    maxDelayMs: 30000,
    jitterRatio: 0.25,
    statusMap: { connected: 'open', reconnecting: 'closed', offline: 'closed' },
    returnMode: 'controller',
    onMessage,
    onError,
    onStatusChange,
    refreshAuth: refreshAuthSessionForWebSocket,
    onRevoked: notifyWorkspaceAccessRevoked,
  });
};

export const supportService = {
  getConfig: async () => {
    const response = await apiClient.get('/support/config');
    return response.data;
  },
  createRequest: async (data, config = {}) => {
    const response = await apiClient.post('/support/requests', data, config);
    return response.data;
  },
};

export { projectsService } from './projectsService';
export { taskService, connectTasksWebSocket } from '../modules/tasks/services/taskService';
export { analyticsService } from './analyticsService';
export { auditLogsService } from './auditLogsService';
export { discussionsService } from './discussionsService';
export { filesService } from './filesService';
export { membersService } from './membersService';
export { settingsService } from './settingsService';
export { ticketsService, createTicketsWebSocket } from './ticketsService';
