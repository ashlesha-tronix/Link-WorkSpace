import React from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { useAuth, AuthContext, AuthProvider } from '../context/AuthContext';
import { isOnboardingPath, isWorkspacePath } from '../utils/navigation';
import { sanitizeInternalRedirect } from '../utils/authCookieHelpers';
import { AlertTriangle, RefreshCw, LogOut } from 'lucide-react';

export { useAuth, AuthContext, AuthProvider };

/**
 * ProtectedRoute
 * Authoritative guard for authenticated application routes.
 *
 * Requirements:
 * 1. Reads authenticated user session from one centralized place (AuthContext).
 * 2. Displays a neutral loading state while session verification is in progress.
 * 3. Only a 401 response from GET /auth/me means 'logged out'. Timeouts, network errors and 5xx
 *    must NOT log the user out or clear tokens; shows error state with Retry/Logout.
 * 4. organization_required === true:
 *    - All workspace routes redirect to /onboarding (or /onboarding/waiting if a pending join request exists).
 *    - Permitted to access /onboarding routes.
 * 5. organization_required === false:
 *    - Any onboarding route redirects to /workspace/dashboard.
 *    - Permitted to access workspace routes.
 * 6. Automatically re-evaluates route authorization when AuthContext user state changes.
 */
export const ProtectedRoute = ({ children }) => {
  const location = useLocation();
  const {
    user,
    isAuthenticated,
    isLoading,
    error,
    hasPendingJoinRequest,
    revocationNotice,
    switchOrganization,
    retry,
    logout,
  } = useAuth();
  const [switchingOrgId, setSwitchingOrgId] = React.useState(null);
  const [switchError, setSwitchError] = React.useState(null);

  // 1. Neutral loading state with no flash of the dashboard or onboarding
  if (isLoading) {
    return (
      <div className="min-h-screen bg-canvas-main flex flex-col items-center justify-center p-6 text-center">
        <div className="w-10 h-10 border-3 border-indigo-600/20 border-t-indigo-600 rounded-full animate-spin mb-4" />
        <p className="font-body text-sm font-medium text-text-secondary animate-pulse">
          Verifying workspace authorization...
        </p>
      </div>
    );
  }

  // 2. Non-401 Error State: session preserved with Retry and Logout buttons
  if (error && !isAuthenticated) {
    return (
      <div className="min-h-screen bg-canvas-main flex flex-col items-center justify-center p-6 text-center">
        <div className="w-12 h-12 rounded-xl bg-amber-50 border border-amber-200 flex items-center justify-center text-amber-600 mb-4 shadow-xs">
          <AlertTriangle className="w-6 h-6" />
        </div>
        <h2 className="font-headline text-lg font-semibold text-text-primary mb-2">
          We could not verify your session
        </h2>
        <p className="font-body text-sm text-text-secondary max-w-md mb-6">
          A network or server issue prevented us from verifying your credentials. Your session has been preserved. Please retry or sign out.
        </p>
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={retry}
            className="flex items-center gap-2 px-4 py-2 rounded-lg bg-btn-primary hover:bg-btn-primary-hover text-white text-sm font-medium transition-colors shadow-xs"
          >
            <RefreshCw className="w-4 h-4" />
            <span>Retry</span>
          </button>
          <button
            type="button"
            onClick={logout}
            className="flex items-center gap-2 px-4 py-2 rounded-lg border border-border-subtle bg-surface-card hover:bg-canvas-lavender text-text-secondary hover:text-text-primary text-sm font-medium transition-colors shadow-xs"
          >
            <LogOut className="w-4 h-4" />
            <span>Logout</span>
          </button>
        </div>
      </div>
    );
  }

  // 3. Unauthenticated user (401 or explicit logout / missing tokens) redirects to login
  if (!isAuthenticated) {
    if (location.pathname === '/auth/login') {
      return null;
    }
    return <Navigate to="/auth/login" state={{ from: location }} replace />;
  }

  const currentPath = location.pathname;
  const isLegalAcceptRoute = currentPath === '/legal/accept' || currentPath === '/legal/accept/';
  const requiresLegalAcceptance = Boolean(user?.legal_acceptance_required);

  if (requiresLegalAcceptance && !isLegalAcceptRoute) {
    const returnTarget = `${location.pathname}${location.search || ''}`;
    return (
      <Navigate
        to={`/legal/accept?redirect=${encodeURIComponent(returnTarget)}`}
        replace
      />
    );
  }

  const isOrgRequired = Boolean(user?.organization_required);

  if (!requiresLegalAcceptance && isLegalAcceptRoute) {
    const queryRedirect = sanitizeInternalRedirect(
      new URLSearchParams(location.search || '').get('redirect') || ''
    );
    const dest =
      queryRedirect && !queryRedirect.startsWith('/legal/accept')
        ? queryRedirect
        : isOrgRequired
          ? '/onboarding'
          : '/workspace/dashboard';
    return <Navigate to={dest} replace />;
  }

  const isWorkspace = isWorkspacePath(currentPath);
  const isOnboarding = isOnboardingPath(currentPath);
  const revokedReason = user?.access_revoked_reason || revocationNotice?.code || null;
  const isRevokedAccess =
    Boolean(revokedReason) &&
    ['membership_suspended', 'membership_revoked', 'membership_pending', 'invitation_pending'].includes(revokedReason);

  // 4A. Explicit suspended / revoked / pending membership in selected workspace
  if (isOrgRequired && isRevokedAccess && isWorkspace) {
    const activeOtherOrgs = Array.isArray(user?.memberships) ? user.memberships : [];
    const handleSwitchOrg = async (orgId) => {
      try {
        setSwitchingOrgId(orgId);
        setSwitchError(null);
        await switchOrganization(orgId);
      } catch (err) {
        setSwitchError(err?.response?.data?.detail?.message || err?.message || 'Unable to switch organization.');
      } finally {
        setSwitchingOrgId(null);
      }
    };

    return (
      <div className="min-h-screen bg-[#F9F9FB] dark:bg-[#141529] flex flex-col items-center justify-center p-6 text-center">
        <div className="max-w-lg w-full bg-white dark:bg-[#1a1b32] border border-[#E5E5EF] dark:border-[#2e2f41] rounded-2xl p-8 shadow-sm space-y-5">
          <div className="w-12 h-12 rounded-xl bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800/40 flex items-center justify-center text-[#F55354] mx-auto">
            <AlertTriangle className="w-6 h-6" />
          </div>
          <div className="space-y-2">
            <h2 className="font-headline text-lg font-bold text-[#141529] dark:text-white">
              Workspace Access Restricted
            </h2>
            <p className="font-body text-sm text-[#5C5C70] dark:text-[#a0a0b8]">
              {revocationNotice?.message ||
                'Your organization membership is currently suspended, pending acceptance, or has been revoked. Contact your workspace administrator for assistance.'}
            </p>
          </div>

          {activeOtherOrgs.length > 0 && (
            <div className="pt-2 border-t border-[#E5E5EF] dark:border-[#2e2f41] space-y-2.5 text-left">
              <span className="text-xs font-bold uppercase tracking-wider text-[#9C9CA9] block">
                Switch to an Authorized Organization
              </span>
              <div className="space-y-2">
                {activeOtherOrgs.map((org) => (
                  <button
                    key={org.id}
                    type="button"
                    disabled={switchingOrgId === org.id}
                    onClick={() => handleSwitchOrg(org.id)}
                    className="w-full px-4 py-2.5 rounded-xl bg-[#F5F4FC] dark:bg-[#242542] hover:bg-[#eeecff] border border-[#E5E5EF] dark:border-[#2e2f41] flex items-center justify-between text-xs font-bold text-[#141529] dark:text-white transition-colors cursor-pointer disabled:opacity-50"
                  >
                    <span>{org.name || org.id}</span>
                    <span className="text-[#6040F0] dark:text-[#cabeff]">
                      {switchingOrgId === org.id ? 'Switching...' : `Open (${org.role}) →`}
                    </span>
                  </button>
                ))}
              </div>
              {switchError && (
                <p className="text-xs text-[#F55354] font-medium">{switchError}</p>
              )}
            </div>
          )}

          <div className="flex flex-wrap items-center justify-center gap-3 pt-2">
            <button
              type="button"
              onClick={retry}
              className="flex items-center gap-2 px-4 py-2 rounded-lg bg-[#6040F0] hover:bg-[#5639D8] text-white text-sm font-medium transition-colors shadow-xs cursor-pointer"
            >
              <RefreshCw className="w-4 h-4" />
              <span>Refresh Status</span>
            </button>
            <button
              type="button"
              onClick={logout}
              className="flex items-center gap-2 px-4 py-2 rounded-lg border border-[#E5E5EF] dark:border-[#2e2f41] bg-white dark:bg-[#141529] hover:bg-[#F5F4FC] text-[#5C5C70] dark:text-[#cabeff] text-sm font-medium transition-colors shadow-xs cursor-pointer"
            >
              <LogOut className="w-4 h-4" />
              <span>Sign Out</span>
            </button>
          </div>
        </div>
      </div>
    );
  }

  // 4B. organization_required true: workspace & profile completion routes redirect to /onboarding or /onboarding/waiting
  const isProfileOnboarding = currentPath === '/onboarding/profile' || currentPath === '/onboarding/profile/';
  if (isOrgRequired) {
    if (isWorkspace || isProfileOnboarding) {
      const destination = hasPendingJoinRequest ? '/onboarding/waiting' : '/onboarding';
      return <Navigate to={destination} replace />;
    }
    if (hasPendingJoinRequest && (currentPath === '/onboarding' || currentPath === '/onboarding/')) {
      return <Navigate to="/onboarding/waiting" replace />;
    }
  }

  // 5. organization_required false: org onboarding routes redirect to /workspace/dashboard,
  // while /onboarding/profile remains accessible for post-org profile completion without forcing existing users.
  if (!isOrgRequired) {
    if (isOnboarding && !isProfileOnboarding) {
      return <Navigate to="/workspace/dashboard" replace />;
    }
  }

  // 6. Authorized - render child views with current user context
  return React.isValidElement(children) && typeof children.type !== 'string'
    ? React.cloneElement(children, { currentUser: user })
    : children;
};

export default ProtectedRoute;
