import React, { useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { AlertCircle, ArrowLeft, Eye, EyeOff, Lock, ShieldCheck } from 'lucide-react';
import { useAuth } from '../../../context/AuthContext';
import { useToast } from '../../../context/ToastContext';
import { authService, getApiErrorMessage } from '../../../services/api';
import { sanitizeInternalRedirect } from '../../../utils/authCookieHelpers';
import { getGoogleOAuthErrorMessage } from '../constants/authConstants';

/**
 * Route: /auth/google/callback
 * Completes backend-verified Google OAuth login, or prompts password confirmation
 * before linking a Google identity to an existing password-based account.
 */
export const GoogleCallbackPage = () => {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const toast = useToast();
  const { refreshUser } = useAuth();

  const statusParam = (searchParams.get('status') || '').toLowerCase();
  const oauthErrorParam = searchParams.get('oauth_error') || '';
  const challenge = searchParams.get('challenge') || '';
  const pendingEmail = searchParams.get('email') || '';
  const safeRedirect = sanitizeInternalRedirect(searchParams.get('redirect') || '');

  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [isSubmittingLink, setIsSubmittingLink] = useState(false);
  const [errorMessage, setErrorMessage] = useState(() =>
    oauthErrorParam ? getGoogleOAuthErrorMessage(oauthErrorParam) : ''
  );

  const completedRef = useRef(false);

  const routeAfterAuth = (userObj) => {
    const destination =
      safeRedirect ||
      (userObj && !userObj.organization_required ? '/workspace/dashboard' : '/onboarding');
    if (userObj?.legal_acceptance_required && !destination.startsWith('/legal/accept')) {
      navigate(`/legal/accept?redirect=${encodeURIComponent(destination)}`, { replace: true });
    } else {
      navigate(destination, { replace: true });
    }
  };

  useEffect(() => {
    if (statusParam !== 'success' || completedRef.current) {
      return;
    }
    completedRef.current = true;

    let active = true;
    refreshUser({ force: true })
      .then((refreshedUser) => {
        if (!active) return;
        if (!refreshedUser) {
          setErrorMessage('Google sign-in completed, but your session could not be verified. Please try again.');
          return;
        }
        toast.success('Signed in with Google.');
        routeAfterAuth(refreshedUser);
      })
      .catch((err) => {
        if (!active) return;
        setErrorMessage(
          getApiErrorMessage(err, 'Unable to finalize Google sign-in session. Please try signing in again.')
        );
      });

    return () => {
      active = false;
    };
  }, [statusParam]);

  const handleConfirmLink = async (e) => {
    e.preventDefault();
    setErrorMessage('');

    if (!password) {
      setErrorMessage('Please enter your existing account password to confirm Google linking.');
      return;
    }

    setIsSubmittingLink(true);
    try {
      await authService.confirmGoogleAccountLink({ challenge, password });
      const refreshedUser = await refreshUser({ force: true });
      toast.success('Google Sign-In linked to your account.');
      routeAfterAuth(refreshedUser);
    } catch (err) {
      setErrorMessage(
        getApiErrorMessage(err, 'Unable to link Google Sign-In. Please verify your password and try again.')
      );
    } finally {
      setIsSubmittingLink(false);
    }
  };

  if (statusParam === 'link_required' && challenge) {
    return (
      <div className="w-full">
        <div className="text-center mb-6">
          <div className="w-12 h-12 rounded-xl bg-canvas-lavender text-btn-primary mx-auto mb-3 flex items-center justify-center shadow-sm">
            <ShieldCheck className="w-6 h-6" aria-hidden="true" />
          </div>
          <h2 className="font-headline text-xl font-bold text-text-primary">
            Confirm Account Linking
          </h2>
          <p className="font-body text-xs sm:text-sm text-text-secondary mt-1.5 leading-relaxed">
            An existing password account uses{' '}
            <span className="font-semibold text-text-primary">{pendingEmail || 'this email'}</span>.
            Enter your existing password once to link Google Sign-In safely.
          </p>
        </div>

        {errorMessage && (
          <div
            role="alert"
            className="mb-4 p-3 rounded-xl bg-error-container/40 border border-error/20 flex items-start gap-2.5 text-error"
          >
            <AlertCircle className="w-4 h-4 flex-shrink-0 mt-0.5" aria-hidden="true" />
            <span className="font-body text-xs sm:text-sm leading-tight">{errorMessage}</span>
          </div>
        )}

        <form onSubmit={handleConfirmLink} className="space-y-4">
          <div className="space-y-1.5">
            <label
              htmlFor="link-password"
              className="block font-label-md text-xs sm:text-label-md text-text-primary font-semibold"
            >
              Existing Account Password
            </label>
            <div className="relative rounded-xl shadow-xs">
              <div className="absolute inset-y-0 left-0 pl-3.5 flex items-center pointer-events-none text-text-muted">
                <Lock className="w-4 h-4" aria-hidden="true" />
              </div>
              <input
                id="link-password"
                type={showPassword ? 'text' : 'password'}
                required
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Enter your account password"
                className="w-full pl-10 pr-11 py-3 bg-canvas-main border border-border-subtle rounded-xl font-body text-sm text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-btn-primary/25 focus:border-btn-primary"
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                aria-label={showPassword ? 'Hide password' : 'Show password'}
                className="absolute inset-y-0 right-0 pr-3.5 flex items-center text-text-muted hover:text-text-primary cursor-pointer"
              >
                {showPassword ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
            </div>
          </div>

          <button
            type="submit"
            disabled={isSubmittingLink}
            className="w-full py-3 px-4 bg-btn-primary hover:bg-primary-hover text-white font-semibold text-sm rounded-xl shadow-md transition-all flex items-center justify-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed cursor-pointer"
          >
            {isSubmittingLink && (
              <span
                className="w-4 h-4 border-2 border-white border-t-transparent rounded-full animate-spin"
                aria-hidden="true"
              />
            )}
            <span>{isSubmittingLink ? 'Linking & Signing In...' : 'Verify Password & Link Google'}</span>
          </button>
        </form>

        <div className="mt-5 text-center">
          <Link
            to="/auth/login"
            className="inline-flex items-center gap-1.5 text-xs sm:text-sm font-medium text-text-secondary hover:text-text-primary transition-colors"
          >
            <ArrowLeft className="w-4 h-4" aria-hidden="true" />
            <span>Cancel and return to Login</span>
          </Link>
        </div>
      </div>
    );
  }

  if (statusParam === 'success' && !errorMessage) {
    return (
      <div className="w-full py-8 flex flex-col items-center text-center">
        <div className="w-10 h-10 border-3 border-btn-primary/20 border-t-btn-primary rounded-full animate-spin mb-4" />
        <h2 className="font-headline text-lg font-bold text-text-primary">
          Completing Google Sign-In...
        </h2>
        <p className="font-body text-xs sm:text-sm text-text-secondary mt-1.5">
          Verifying your workspace session securely.
        </p>
      </div>
    );
  }

  return (
    <div className="w-full text-center space-y-4 py-2">
      <div className="w-12 h-12 rounded-xl bg-error-container/40 text-error mx-auto flex items-center justify-center">
        <AlertCircle className="w-6 h-6" aria-hidden="true" />
      </div>
      <h2 className="font-headline text-lg font-bold text-text-primary">
        Google Sign-In Could Not Complete
      </h2>
      <p className="font-body text-xs sm:text-sm text-text-secondary leading-relaxed">
        {errorMessage || getGoogleOAuthErrorMessage(oauthErrorParam || 'provider_error')}
      </p>
      <div className="pt-2">
        <Link
          to={safeRedirect ? `/auth/login?redirect=${encodeURIComponent(safeRedirect)}` : '/auth/login'}
          className="inline-flex items-center justify-center gap-2 px-5 py-2.5 rounded-xl bg-btn-primary hover:bg-primary-hover text-white text-sm font-semibold transition-all"
        >
          <ArrowLeft className="w-4 h-4" aria-hidden="true" />
          <span>Back to Login</span>
        </Link>
      </div>
    </div>
  );
};

export default GoogleCallbackPage;
