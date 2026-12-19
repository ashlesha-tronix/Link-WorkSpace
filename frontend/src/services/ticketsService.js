import {
  apiClient,
  authService,
  buildWebSocketUrl,
  notifyWorkspaceAccessRevoked,
  refreshAuthSessionForWebSocket,
  resolveApiUrl,
} from './api';
import { subscribeToManagedWebSocket } from '../utils/wsConnectionManager';

const inFlightTicketGets = new Map();

function getTicketRequestScopeKey() {
  try {
    const user = authService?.getCurrentUserSync?.();
    if (!user) return 'anon';
    const userId = user.id || 'unknown';
    const orgId = user.organization_id || user.active_organization_id || user.workspace_id || 'no-org';
    return `${userId}:${orgId}`;
  } catch {
    return 'anon';
  }
}

export function clearInFlightTicketGets() {
  inFlightTicketGets.clear();
}

if (typeof window !== 'undefined') {
  const handleScopeReset = () => clearInFlightTicketGets();
  window.addEventListener('auth-session-expired', handleScopeReset);
  window.addEventListener('workspace-access-revoked', handleScopeReset);
  window.addEventListener('auth-user-updated', handleScopeReset);
}

function coalesceTicketGet(key, fn) {
  const scopedKey = `${getTicketRequestScopeKey()}|${key}`;
  if (inFlightTicketGets.has(scopedKey)) {
    return inFlightTicketGets.get(scopedKey);
  }
  const promise = Promise.resolve()
    .then(fn)
    .finally(() => {
      if (inFlightTicketGets.get(scopedKey) === promise) {
        inFlightTicketGets.delete(scopedKey);
      }
    });
  inFlightTicketGets.set(scopedKey, promise);
  return promise;
}

function stableTicketParamsKey(params = {}) {
  const entries = Object.entries(params || {})
    .filter(([, v]) => v !== undefined && v !== null && v !== '')
    .sort(([a], [b]) => a.localeCompare(b));
  return JSON.stringify(entries);
}

/**
 * Tickets API Service
 * Handles tickets, stats, board, priority views, comments, and attachments
 */
export const ticketsService = {
  getStats: async (params = {}) => {
    return coalesceTicketGet(`stats:${stableTicketParamsKey(params)}`, async () => {
      const res = await apiClient.get('/tickets/stats', { params });
      return res.data;
    });
  },

  getTickets: async (params = {}) => {
    return coalesceTicketGet(`list:${stableTicketParamsKey(params)}`, async () => {
      const res = await apiClient.get('/tickets', { params });
      return res.data;
    });
  },

  getPendingAcknowledgments: async (config = {}) => {
    const res = await apiClient.get('/tickets/pending-acknowledgments', config);
    return res.data;
  },

  getBoard: async (params = {}) => {
    return coalesceTicketGet(`board:${stableTicketParamsKey(params)}`, async () => {
      const res = await apiClient.get('/tickets/board', { params });
      return res.data;
    });
  },

  getPriority: async (params = {}) => {
    const res = await apiClient.get('/tickets/priority', { params });
    return res.data;
  },

  getCritical: async (params = {}) => {
    const res = await apiClient.get('/tickets/critical', { params });
    return res.data;
  },

  getTicket: async (ticketId) => {
    return coalesceTicketGet(`detail:${ticketId}`, async () => {
      const res = await apiClient.get(`/tickets/${ticketId}`);
      return res.data;
    });
  },

  getSlaConfig: async () => {
    const res = await apiClient.get('/settings/sla');
    return res.data;
  },

  getSlaPolicies: async () => {
    const res = await apiClient.get('/sla/policies');
    return res.data;
  },

  createTicket: async (ticketData, config = {}) => {
    const res = await apiClient.post('/tickets', ticketData, config);
    return res.data;
  },

  updateTicket: async (ticketId, updateData) => {
    const res = await apiClient.patch(`/tickets/${ticketId}`, updateData);
    return res.data;
  },

  deleteTicket: async (ticketId) => {
    const res = await apiClient.delete(`/tickets/${ticketId}`);
    return res.data;
  },

  addComment: async (ticketId, commentData) => {
    const res = await apiClient.post(`/tickets/${ticketId}/comments`, commentData);
    return res.data;
  },

  getAttachments: async (ticketId) => {
    return coalesceTicketGet(`attachments:${ticketId}`, async () => {
      const res = await apiClient.get(`/tickets/${ticketId}/attachments`);
      return res.data;
    });
  },

  getHandoffs: async (ticketId) => {
    return coalesceTicketGet(`handoffs:${ticketId}`, async () => {
      const res = await apiClient.get(`/tickets/${ticketId}/handoffs`);
      return res.data;
    });
  },

  addAttachment: async (ticketId, fileOrFormData, onUploadProgress, options = {}) => {
    let payload = fileOrFormData;
    let headers = {};
    if (fileOrFormData instanceof File) {
      const formData = new FormData();
      formData.append('file', fileOrFormData);
      if (options?.scope) {
        formData.append('scope', options.scope);
      }
      payload = formData;
      headers = { 'Content-Type': 'multipart/form-data' };
    } else if (fileOrFormData instanceof FormData) {
      if (options?.scope && !fileOrFormData.has('scope')) {
        fileOrFormData.append('scope', options.scope);
      }
      payload = fileOrFormData;
      headers = { 'Content-Type': 'multipart/form-data' };
    }
    const res = await apiClient.post(`/tickets/${ticketId}/attachments`, payload, {
      headers,
      onUploadProgress,
    });
    return res.data;
  },

  getAttachmentPreviewBlob: async (ticketId, attachmentId) => {
    const res = await apiClient.get(`/tickets/${ticketId}/attachments/${attachmentId}/preview`, {
      responseType: 'blob',
    });
    return res.data;
  },

  downloadAttachment: async (ticketId, attachmentId, fileName = 'attachment') => {
    const res = await apiClient.get(`/tickets/${ticketId}/attachments/${attachmentId}/download`, {
      responseType: 'blob',
    });
    const blob = new Blob([res.data], { type: res.headers?.['content-type'] || 'application/octet-stream' });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', fileName);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
    return true;
  },

  deleteAttachment: async (ticketId, attachmentId) => {
    const res = await apiClient.delete(`/tickets/${ticketId}/attachments/${attachmentId}`);
    return res.data;
  },

  changeStatus: async (ticketId, data) => {
    const res = await apiClient.patch(`/tickets/${ticketId}/status`, data);
    return res.data;
  },

  changeSeverity: async (ticketId, data) => {
    const res = await apiClient.patch(`/tickets/${ticketId}/severity`, data);
    return res.data;
  },

  reassignTicket: async (ticketId, data) => {
    const res = await apiClient.patch(`/tickets/${ticketId}/assignee`, data);
    return res.data;
  },

  changeDeadline: async (ticketId, data) => {
    const res = await apiClient.patch(`/tickets/${ticketId}/deadline`, data);
    return res.data;
  },

  reopenTicket: async (ticketId, data) => {
    const res = await apiClient.post(`/tickets/${ticketId}/reopen`, data);
    return res.data;
  },

  closeTicket: async (ticketId, data) => {
    const res = await apiClient.post(`/tickets/${ticketId}/close`, data);
    return res.data;
  },

  acceptTicket: async (ticketId, data = {}) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/accept`, data);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('mandatory-ack-revalidate', { detail: { ticketId, action: 'accepted' } }));
    }
    return res.data;
  },

  startWork: async (ticketId, data = {}) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/start-work`, data);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('mandatory-ack-revalidate', { detail: { ticketId, action: 'started_work' } }));
    }
    return res.data;
  },

  declineTicket: async (ticketId, data) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/decline`, data);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('mandatory-ack-revalidate', { detail: { ticketId, action: 'declined' } }));
    }
    return res.data;
  },

  passTicket: async (ticketId, data) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/pass`, data);
    return res.data;
  },

  holdTicket: async (ticketId, data) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/hold`, data);
    return res.data;
  },

  resumeTicket: async (ticketId, data = {}) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/resume`, data);
    return res.data;
  },

  reassignTicketByOwner: async (ticketId, data) => {
    clearInFlightTicketGets();
    const res = await apiClient.post(`/tickets/${ticketId}/reassign`, data);
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('mandatory-ack-revalidate', { detail: { ticketId, action: 'reassigned' } }));
    }
    return res.data;
  },

  getAttachmentDownloadUrl: (ticketId, attachmentId) => {
    return resolveApiUrl(`/api/v1/tickets/${ticketId}/attachments/${attachmentId}/download`);
  },

  createTicketsWebSocket: (workspaceId, onEvent) => createTicketsWebSocket(workspaceId, onEvent),
};

/**
 * Helper to resolve active workspace ID strictly from authenticated context.
 * Returns null if no verified organization or workspace ID is present.
 */
export const getAuthenticatedWorkspaceId = (explicitWorkspaceId) => {
  // Authoritative tenant identity from authenticated session
  const user = authService.getCurrentUserSync();
  const authoritativeOrgId =
    user?.organization_id ||
    user?.organization?.id ||
    user?.workspace_id ||
    null;

  // Validate explicit workspace ID against authenticated tenant identity
  if (
    explicitWorkspaceId &&
    typeof explicitWorkspaceId === 'string' &&
    explicitWorkspaceId.trim() &&
    explicitWorkspaceId !== 'null' &&
    explicitWorkspaceId !== 'undefined'
  ) {
    const trimmed = explicitWorkspaceId.trim();
    if (authoritativeOrgId) {
      if (trimmed === authoritativeOrgId || (user?.organization?.slug && trimmed === user.organization.slug)) {
        return trimmed;
      }
      // Explicit ID does not match authenticated tenant; enforce verified tenant identity
      return authoritativeOrgId;
    }
    // If no authenticated tenant identity exists, disallow unverified explicit workspace IDs
    return null;
  }

  return authoritativeOrgId;
};

/**
 * Real-time WebSocket connection for ticket events scoped strictly to authenticated workspace.
 */
export const createTicketsWebSocket = (workspaceId, onEvent, onStatusChange) => {
  const user = authService.getCurrentUserSync();
  const resolvedWorkspaceId = getAuthenticatedWorkspaceId(workspaceId);

  // If user session or workspace ID is missing, transition to disconnected state without connecting
  if (!user?.id || !resolvedWorkspaceId) {
    if (typeof onStatusChange === 'function') onStatusChange(false);
    const noopCleanup = () => {};
    noopCleanup.close = noopCleanup;
    return noopCleanup;
  }

  const wsUrl = buildWebSocketUrl(`/api/v1/tickets/ws/${encodeURIComponent(resolvedWorkspaceId)}`);
  return subscribeToManagedWebSocket({
    channelKey: `tickets:${wsUrl}:${resolvedWorkspaceId}`,
    url: wsUrl,
    isSessionActive: () => {
      const currentUser = authService.getCurrentUserSync();
      return Boolean(currentUser?.id && getAuthenticatedWorkspaceId(workspaceId) === resolvedWorkspaceId);
    },
    maxRetries: 5,
    baseDelayMs: 1000,
    maxDelayMs: 30000,
    jitterRatio: 0.25,
    statusMap: { connected: true, reconnecting: false, offline: false },
    returnMode: 'function',
    onMessage: onEvent,
    onStatusChange,
    refreshAuth: refreshAuthSessionForWebSocket,
    onRevoked: notifyWorkspaceAccessRevoked,
  });
};

export const connectTicketsWebSocket = createTicketsWebSocket;
ticketsService.createTicketsWebSocket = createTicketsWebSocket;
ticketsService.connectTicketsWebSocket = createTicketsWebSocket;

export default ticketsService;

