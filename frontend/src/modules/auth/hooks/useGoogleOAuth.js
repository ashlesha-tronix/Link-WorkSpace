import { useState, useEffect, useCallback } from 'react';
import { authService, getApiErrorMessage } from '../../../services/api';
import { AUTH_TEXT, getGoogleOAuthErrorMessage } from '../constants/authConstants';

/**
 * Shared Google OAuth initiation & provider-availability hook for LoginPage and RegisterPage.
 */
export function useGoogleOAuth({ intent = 'login', safeRedirect = null, onError } = {}) {
  const [googleAvailable, setGoogleAvailable] = useState(true);
  const [googleUnavailableReason, setGoogleUnavailableReason] = useState(
    'Google Sign-In is not configured in this environment.'
  );
  const [isGoogleLoading, setIsGoogleLoading] = useState(false);

  useEffect(() => {
    let active = true;
    authService
      .getAuthProviders()
      .then((res) => {
        if (!active) return;
        const g = res?.google;
        if (g && g.enabled === false) {
          setGoogleAvailable(false);
          setGoogleUnavailableReason(
            getGoogleOAuthErrorMessage(g.error_code || 'google_oauth_unconfigured')
          );
        }
      })
      .catch(() => {
        // Keep button clickable cleanly so explicit server/network feedback is shown on click
      });
    return () => {
      active = false;
    };
  }, []);

  const handleGoogleAuth = useCallback(async (extraPayload = {}) => {
    setIsGoogleLoading(true);
    try {
      const data = await authService.startGoogleAuth({
        intent,
        redirect: safeRedirect,
        ...(extraPayload && typeof extraPayload === 'object' ? extraPayload : {}),
      });
      if (data?.authorization_url) {
        window.location.assign(data.authorization_url);
        return;
      }
      onError?.(AUTH_TEXT.networkError);
      setIsGoogleLoading(false);
    } catch (err) {
      let msg = AUTH_TEXT.networkError;
      if (err?.response) {
        if (err.response.status === 503) {
          setGoogleAvailable(false);
        }
        msg = getApiErrorMessage(err, 'Google Sign-In is currently unavailable.');
      }
      onError?.(msg, err);
      setIsGoogleLoading(false);
    }
  }, [intent, safeRedirect, onError]);

  return {
    googleAvailable,
    googleUnavailableReason,
    isGoogleLoading,
    handleGoogleAuth,
  };
}

export default useGoogleOAuth;
