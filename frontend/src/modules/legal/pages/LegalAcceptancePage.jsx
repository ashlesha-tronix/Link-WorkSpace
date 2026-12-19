import React, { useEffect, useState, useCallback } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { ShieldCheck, FileText, Shield, AlertCircle, Loader2, ExternalLink, ArrowRight } from 'lucide-react';
import { legalService } from '../../../services/legalService';
import { authService, getApiErrorMessage } from '../../../services/api';
import { useAuth } from '../../../context/AuthContext';
import { useToast } from '../../../context/ToastContext';
import { sanitizeInternalRedirect } from '../../../utils/authCookieHelpers';

/**
 * Route: /legal/accept
 * Dedicated acknowledgment screen for authenticated existing users who have not yet
 * accepted active Terms & Conditions / Privacy Policy versions, or when an updated
 * version requires renewed acceptance.
 */
export const LegalAcceptancePage = () => {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const toast = useToast();
  const { user, refreshUser } = useAuth();

  const rawRedirect = sanitizeInternalRedirect(searchParams.get('redirect') || '');
  const safeRedirect = rawRedirect && !rawRedirect.startsWith('/legal/accept') ? rawRedirect : '';

  const [statusData, setStatusData] = useState(null);
  const [loadingStatus, setLoadingStatus] = useState(true);
  const [acceptTerms, setAcceptTerms] = useState(false);
  const [acknowledgePrivacy, setAcknowledgePrivacy] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState('');

  const loadStatus = useCallback(async () => {
    setLoadingStatus(true);
    setErrorMessage('');
    try {
      const res = await legalService.getMyLegalStatus();
      setStatusData(res);
      if (res?.policies_published && !res?.requires_acceptance) {
        const syncedUser = user?.legal_acceptance_required
          ? await refreshUser({ force: true, silent: true }).catch(() => null)
          : null;
        const effectiveOrgRequired =
          syncedUser?.organization_required ?? user?.organization_required;
        const dest = safeRedirect || (effectiveOrgRequired ? '/onboarding' : '/workspace/dashboard');
        navigate(dest, { replace: true });
      }
    } catch (err) {
      setErrorMessage(
        getApiErrorMessage(err, 'Unable to load current legal policy requirements. Please try again.')
      );
    } finally {
      setLoadingStatus(false);
    }
  }, [navigate, refreshUser, safeRedirect, user?.legal_acceptance_required, user?.organization_required]);

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setErrorMessage('');

    if (!acceptTerms || !acknowledgePrivacy) {
      setErrorMessage('Please accept the Terms & Conditions and acknowledge the Privacy Policy to continue.');
      return;
    }

    const termsInfo = statusData?.terms;
    const privacyInfo = statusData?.privacy;
    if (!termsInfo?.version || !privacyInfo?.version) {
      setErrorMessage('Active policy versions could not be verified. Please reload and try again.');
      return;
    }

    setSubmitting(true);
    try {
      await legalService.acceptLegalPolicies({
        accept_terms: true,
        acknowledge_privacy: true,
        terms_version: termsInfo.version,
        privacy_version: privacyInfo.version,
        terms_policy_id: termsInfo.id,
        privacy_policy_id: privacyInfo.id,
      });
      const updatedUser = await refreshUser({ force: true, silent: true }).catch(() => null);
      if (updatedUser) {
        authService.setCurrentUserCache(updatedUser);
        if (typeof window !== 'undefined') {
          window.dispatchEvent(new CustomEvent('auth-user-updated', { detail: updatedUser }));
        }
      }
      toast.success('Legal policy acceptance recorded.');
      const dest =
        safeRedirect ||
        (updatedUser?.organization_required ?? user?.organization_required
          ? '/onboarding'
          : '/workspace/dashboard');
      navigate(dest, { replace: true });
    } catch (err) {
      const errCode = err?.response?.data?.detail?.code || err?.errorCode;
      if (err?.response?.status === 409 && errCode === 'stale_legal_policy_version') {
        setAcceptTerms(false);
        setAcknowledgePrivacy(false);
        setErrorMessage(
          'A newer policy version was published while this screen was open. Please review the updated policies below.'
        );
        await loadStatus();
      } else {
        setErrorMessage(
          getApiErrorMessage(err, 'Unable to record policy acceptance right now. Please try again.')
        );
      }
    } finally {
      setSubmitting(false);
    }
  };

  if (loadingStatus) {
    return (
      <div className="w-full max-w-xl bg-surface-card rounded-2xl border border-border-subtle p-8 shadow-sm text-center space-y-3">
        <Loader2 className="w-7 h-7 animate-spin text-btn-primary mx-auto" />
        <p className="text-sm text-text-secondary font-medium">Checking active legal policies...</p>
      </div>
    );
  }

  if (statusData?.production_blocked) {
    return (
      <div className="w-full max-w-xl bg-surface-card rounded-2xl border border-border-subtle p-8 shadow-sm space-y-4">
        <div className="w-12 h-12 rounded-xl bg-amber-50 dark:bg-amber-900/20 text-amber-600 flex items-center justify-center">
          <AlertCircle className="w-6 h-6" aria-hidden="true" />
        </div>
        <h1 className="font-headline text-xl font-bold text-text-primary">
          Legal Policies Unavailable
        </h1>
        <p className="text-sm text-text-secondary leading-relaxed">
          Active Terms &amp; Conditions and Privacy Policy documents have not yet been published by the deployment administrator. Workspace access is paused until publication completes.
        </p>
      </div>
    );
  }

  const isUpdate = statusData?.reason === 'reacceptance_required';
  const termsInfo = statusData?.terms;
  const privacyInfo = statusData?.privacy;

  return (
    <div className="w-full max-w-xl bg-surface-card rounded-2xl border border-border-subtle p-6 sm:p-8 shadow-sm space-y-6">
      <div className="space-y-2 text-center">
        <div className="w-12 h-12 rounded-xl bg-canvas-lavender text-btn-primary mx-auto flex items-center justify-center">
          <ShieldCheck className="w-6 h-6" aria-hidden="true" />
        </div>
        <h1 className="font-headline text-2xl font-bold text-text-primary">
          {isUpdate ? 'Updated Legal Policies Require Review' : 'Review & Accept Legal Policies'}
        </h1>
        <p className="text-xs sm:text-sm text-text-secondary leading-relaxed">
          {isUpdate
            ? 'Our platform Terms & Conditions or Privacy Policy have been updated. Please review the latest versions and confirm acceptance before continuing.'
            : 'Before accessing Live Workspace, please review and accept the active Terms & Conditions and acknowledge the Privacy Policy.'}
        </p>
      </div>

      {errorMessage && (
        <div
          role="alert"
          className="p-3.5 rounded-xl bg-error-container/40 border border-error/20 flex items-start gap-2.5 text-error"
        >
          <AlertCircle className="w-4 h-4 flex-shrink-0 mt-0.5" aria-hidden="true" />
          <span className="text-xs sm:text-sm leading-tight">{errorMessage}</span>
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <Link
          to="/terms"
          target="_blank"
          rel="noopener noreferrer"
          className="p-3.5 rounded-xl border border-border-subtle bg-canvas-main hover:bg-canvas-lavender/60 transition-colors flex items-start justify-between gap-2 group"
        >
          <div className="space-y-0.5">
            <div className="flex items-center gap-1.5 text-xs font-bold text-text-primary group-hover:text-btn-primary">
              <FileText className="w-4 h-4 text-btn-primary" aria-hidden="true" />
              <span>Terms &amp; Conditions</span>
            </div>
            <span className="text-[11px] text-text-muted block">
              {termsInfo ? `v${termsInfo.version} • Effective ${termsInfo.effective_date}` : 'Unavailable'}
            </span>
          </div>
          <ExternalLink className="w-3.5 h-3.5 text-text-muted shrink-0 mt-0.5" aria-hidden="true" />
        </Link>

        <Link
          to="/privacy"
          target="_blank"
          rel="noopener noreferrer"
          className="p-3.5 rounded-xl border border-border-subtle bg-canvas-main hover:bg-canvas-lavender/60 transition-colors flex items-start justify-between gap-2 group"
        >
          <div className="space-y-0.5">
            <div className="flex items-center gap-1.5 text-xs font-bold text-text-primary group-hover:text-btn-primary">
              <Shield className="w-4 h-4 text-btn-primary" aria-hidden="true" />
              <span>Privacy Policy</span>
            </div>
            <span className="text-[11px] text-text-muted block">
              {privacyInfo ? `v${privacyInfo.version} • Effective ${privacyInfo.effective_date}` : 'Unavailable'}
            </span>
          </div>
          <ExternalLink className="w-3.5 h-3.5 text-text-muted shrink-0 mt-0.5" aria-hidden="true" />
        </Link>
      </div>

      <form onSubmit={handleSubmit} className="space-y-4">
        <label className="flex items-start gap-2.5 cursor-pointer select-none">
          <input
            id="accept-terms-checkbox"
            type="checkbox"
            checked={acceptTerms}
            onChange={(e) => setAcceptTerms(e.target.checked)}
            className="w-4 h-4 mt-0.5 rounded text-btn-primary focus:ring-btn-primary/30 border-slate-300 accent-btn-primary cursor-pointer flex-shrink-0"
          />
          <span className="text-xs sm:text-sm text-text-secondary leading-snug">
            I have read and agree to the{' '}
            <Link
              to="/terms"
              target="_blank"
              rel="noopener noreferrer"
              className="font-semibold text-btn-primary hover:underline"
            >
              Terms &amp; Conditions{termsInfo?.version ? ` (v${termsInfo.version})` : ''}
            </Link>
            .
          </span>
        </label>

        <label className="flex items-start gap-2.5 cursor-pointer select-none">
          <input
            id="acknowledge-privacy-checkbox"
            type="checkbox"
            checked={acknowledgePrivacy}
            onChange={(e) => setAcknowledgePrivacy(e.target.checked)}
            className="w-4 h-4 mt-0.5 rounded text-btn-primary focus:ring-btn-primary/30 border-slate-300 accent-btn-primary cursor-pointer flex-shrink-0"
          />
          <span className="text-xs sm:text-sm text-text-secondary leading-snug">
            I have read and acknowledge the{' '}
            <Link
              to="/privacy"
              target="_blank"
              rel="noopener noreferrer"
              className="font-semibold text-btn-primary hover:underline"
            >
              Privacy Policy{privacyInfo?.version ? ` (v${privacyInfo.version})` : ''}
            </Link>
            .
          </span>
        </label>

        <p className="text-[11px] text-text-muted leading-relaxed">
          Acknowledging the Privacy Policy confirms you have reviewed how Live Workspace processes information and does not constitute blanket consent for unrelated personal data processing.
        </p>

        <button
          type="submit"
          disabled={submitting || !acceptTerms || !acknowledgePrivacy}
          className="w-full py-2.5 px-4 rounded-xl bg-btn-primary hover:bg-primary-hover text-white text-sm font-semibold transition-all shadow-sm disabled:opacity-50 disabled:cursor-not-allowed flex items-center justify-center gap-2 cursor-pointer"
        >
          {submitting && <Loader2 className="w-4 h-4 animate-spin" />}
          <span>{submitting ? 'Recording Acceptance...' : 'Confirm & Continue'}</span>
          {!submitting && <ArrowRight className="w-4 h-4" aria-hidden="true" />}
        </button>
      </form>
    </div>
  );
};

export default LegalAcceptancePage;
