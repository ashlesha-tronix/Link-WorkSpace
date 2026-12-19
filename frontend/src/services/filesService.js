import { apiClient, authService } from './api';
import { resolveApiUrl } from '../utils/apiUrl';

const _inFlightLibraryRequests = new Map();

function _buildLibraryRequestKey(params = {}) {
  const u = authService.getCurrentUserSync();
  const uid = u?.id || 'anon';
  const oid = u?.organization_id || 'no-org';
  const normalized = Object.keys(params)
    .sort()
    .reduce((acc, k) => {
      if (params[k] !== undefined && params[k] !== null && params[k] !== '') {
        acc[k] = params[k];
      }
      return acc;
    }, {});
  return `${uid}:${oid}:${JSON.stringify(normalized)}`;
}

export const filesService = {
  listFiles: async (params = {}) => {
    const response = await apiClient.get('/files', { params });
    return response.data;
  },

  getStats: async (params = {}) => {
    const response = await apiClient.get('/files/stats', { params });
    return response.data;
  },

  listLibraryFiles: async (params = {}, options = {}) => {
    const { signal } = options;
    const key = _buildLibraryRequestKey(params);
    if (!signal && _inFlightLibraryRequests.has(key)) {
      return _inFlightLibraryRequests.get(key);
    }

    const reqPromise = apiClient
      .get('/files/library', { params, signal })
      .then((response) => response.data)
      .finally(() => {
        if (_inFlightLibraryRequests.get(key) === reqPromise) {
          _inFlightLibraryRequests.delete(key);
        }
      });

    if (!signal) {
      _inFlightLibraryRequests.set(key, reqPromise);
    }
    return reqPromise;
  },

  getLibraryStats: async (params = {}) => {
    const response = await apiClient.get('/files/library/stats', { params });
    return response.data;
  },

  fetchLibraryPreviewBlob: async (uid) => {
    const response = await apiClient.get(`/files/library/${encodeURIComponent(uid)}/preview`, {
      responseType: 'blob',
    });
    return response.data;
  },

  fetchLibraryPreviewText: async (uid) => {
    const response = await apiClient.get(`/files/library/${encodeURIComponent(uid)}/preview`, {
      responseType: 'text',
      transformResponse: [(data) => data],
    });
    return response.data;
  },

  downloadLibraryFile: async (uid, fileName = 'download') => {
    const response = await apiClient.get(`/files/library/${encodeURIComponent(uid)}/download`, {
      responseType: 'blob',
    });
    const blob = new Blob([response.data]);
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', fileName);
    document.body.appendChild(link);
    link.click();
    link.parentNode?.removeChild(link);
    window.URL.revokeObjectURL(url);
    return true;
  },

  deleteLibraryFile: async (uid) => {
    const response = await apiClient.delete(`/files/library/${encodeURIComponent(uid)}`);
    return response.data;
  },

  uploadFile: async (formData, onUploadProgress = null) => {
    const response = await apiClient.post('/files/upload', formData, {
      headers: {
        'Content-Type': 'multipart/form-data',
      },
      onUploadProgress: onUploadProgress
        ? (evt) => {
            if (evt.total) {
              const pct = Math.min(100, Math.round((evt.loaded * 100) / evt.total));
              onUploadProgress(pct, evt);
            }
          }
        : undefined,
    });
    return response.data;
  },

  registerExternalLink: async (projectId, payload) => {
    const response = await apiClient.post('/files', payload, {
      params: { project_id: projectId },
    });
    return response.data;
  },

  updateFile: async (fileId, payload) => {
    const response = await apiClient.patch(`/files/${fileId}`, payload);
    return response.data;
  },

  fetchPreviewBlob: async (fileId) => {
    const response = await apiClient.get(`/files/${fileId}/preview`, {
      responseType: 'blob',
    });
    return response.data;
  },

  fetchPreviewText: async (fileId) => {
    const response = await apiClient.get(`/files/${fileId}/preview`, {
      responseType: 'text',
      transformResponse: [(data) => data],
    });
    return response.data;
  },

  deleteFile: async (fileId) => {
    const response = await apiClient.delete(`/files/${fileId}`);
    return response.data;
  },

  getDownloadUrl: (fileId) => {
    return resolveApiUrl(`/api/v1/files/${fileId}/download`);
  },

  downloadFile: async (fileId, fileName = 'download') => {
    const response = await apiClient.get(`/files/${fileId}/download`, {
      responseType: 'blob',
    });
    const blob = new Blob([response.data]);
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.setAttribute('download', fileName);
    document.body.appendChild(link);
    link.click();
    link.parentNode?.removeChild(link);
    window.URL.revokeObjectURL(url);
    return true;
  },
};
