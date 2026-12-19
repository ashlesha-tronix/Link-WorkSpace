import { apiClient } from './api';

export const legalService = {
  getActivePolicies: async () => {
    const response = await apiClient.get('/legal/policies');
    return response.data;
  },

  getPolicy: async (policyType) => {
    const response = await apiClient.get(`/legal/policies/${encodeURIComponent(policyType)}`);
    return response.data;
  },

  getMyLegalStatus: async () => {
    const response = await apiClient.get('/legal/status');
    return response.data;
  },

  acceptLegalPolicies: async ({
    accept_terms,
    acknowledge_privacy,
    terms_version,
    privacy_version,
    terms_policy_id,
    privacy_policy_id,
  }) => {
    const response = await apiClient.post('/legal/accept', {
      accept_terms: Boolean(accept_terms),
      acknowledge_privacy: Boolean(acknowledge_privacy),
      terms_version,
      privacy_version,
      terms_policy_id,
      privacy_policy_id,
    });
    return response.data;
  },
};

export default legalService;
