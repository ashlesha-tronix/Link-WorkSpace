import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { FileText, Shield, ArrowLeft, AlertCircle, Calendar, Building2, Mail, Scale, RotateCw } from 'lucide-react';
import { legalService } from '../../../services/legalService';
import { getApiErrorMessage } from '../../../services/api';
import { useAuth } from '../../../context/AuthContext';

/**
 * Public Legal Policy Viewer (/terms and /privacy).
 * Accessible without authentication or organization membership.
 * Never fabricates unpublished legal policies or hardcoded dates/entity names.
 */
export const LegalPolicyPage = ({ policyType = 'terms' }) => {
  const { isAuthenticated } = useAuth();
  const isTerms = policyType === 'terms';
  const defaultTitle = isTerms ? 'Terms & Conditions' : 'Privacy Policy';
  const siblingPath = isTerms ? '/privacy' : '/terms';
  const siblingLabel = isTerms ? 'Privacy Policy' : 'Terms & Conditions';

  const [policy, setPolicy] = useState(null);
  const [loading, setLoading] = useState(true);
  const [errorKind, setErrorKind] = useState(null);
  const [unavailableReason, setUnavailableReason] = useState('');
  const requestSeqRef = useRef(0);
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const loadPolicy = useCallback(async () => {
    const seq = ++requestSeqRef.current;
    setLoading(true);
    setPolicy(null);
    setErrorKind(null);
    setUnavailableReason('');

    try {
      const data = await legalService.getPolicy(policyType);
      if (!isMountedRef.current || seq !== requestSeqRef.current) return;
      if (!data || typeof data !== 'object' || !Array.isArray(data.sections)) {
        setErrorKind('unavailable');
        setUnavailableReason('Unable to load this legal policy right now. Please try again.');
        return;
      }
      setPolicy(data);
    } catch (err) {
      if (!isMountedRef.current || seq !== requestSeqRef.current) return;
      const status = err?.response?.status;
      if (status === 404) {
        setErrorKind('unpublished');
        setUnavailableReason(
          'This policy has not been published yet in this environment. No approved production policy is currently active.'
        );
      } else {
        setErrorKind('unavailable');
        setUnavailableReason(
          getApiErrorMessage(err, 'Unable to load this legal policy right now. Please try again.')
        );
      }
    } finally {
      if (isMountedRef.current && seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, [policyType]);

  useEffect(() => {
    loadPolicy();
  }, [loadPolicy]);

  return (
    <div className="min-h-screen bg-canvas-main text-text-primary flex flex-col">
      <header className="sticky top-0 z-20 bg-surface-card/95 backdrop-blur border-b border-border-subtle">
        <div className="max-w-4xl mx-auto px-4 sm:px-6 h-16 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <Link
              to={isAuthenticated ? '/workspace/dashboard' : '/'}
              className="inline-flex items-center gap-2 text-text-primary hover:text-btn-primary transition-colors font-headline font-bold text-base truncate"
            >
              <span className="w-8 h-8 rounded-lg bg-btn-primary text-white flex items-center justify-center text-xs font-bold shrink-0">
                LW
              </span>
              <span className="truncate">Live Workspace</span>
            </Link>
          </div>
          <nav aria-label="Legal navigation" className="flex items-center gap-3 sm:gap-4 text-xs sm:text-sm font-medium">
            <Link
              to={siblingPath}
              className="text-text-secondary hover:text-btn-primary transition-colors"
            >
              {siblingLabel}
            </Link>
            <Link
              to={isAuthenticated ? '/workspace/dashboard' : '/auth/login'}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-border-subtle bg-canvas-main hover:bg-canvas-lavender text-text-primary transition-colors"
            >
              <ArrowLeft className="w-3.5 h-3.5" aria-hidden="true" />
              <span>{isAuthenticated ? 'Workspace' : 'Sign In'}</span>
            </Link>
          </nav>
        </div>
      </header>

      <main className="flex-1 w-full max-w-4xl mx-auto px-4 sm:px-6 py-8 sm:py-12">
        {loading ? (
          <div className="bg-surface-card rounded-2xl border border-border-subtle p-10 flex flex-col items-center justify-center text-center shadow-xs">
            <div className="w-9 h-9 border-3 border-btn-primary/20 border-t-btn-primary rounded-full animate-spin mb-4" />
            <p className="text-sm text-text-secondary font-medium">Loading {defaultTitle}...</p>
          </div>
        ) : !policy ? (
          <section
            aria-label={`${defaultTitle} unavailable`}
            className="bg-surface-card rounded-2xl border border-border-subtle p-8 sm:p-10 shadow-xs space-y-4"
          >
            <div className="w-12 h-12 rounded-xl bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800/40 text-amber-600 dark:text-amber-400 flex items-center justify-center">
              <AlertCircle className="w-6 h-6" aria-hidden="true" />
            </div>
            <h1 className="font-headline text-2xl font-bold text-text-primary">
              {errorKind === 'unpublished'
                ? `${defaultTitle} — Not Currently Published`
                : `${defaultTitle} — Temporarily Unavailable`}
            </h1>
            <p className="text-sm text-text-secondary leading-relaxed max-w-2xl">
              {unavailableReason}
            </p>
            <div className="pt-2 flex flex-wrap items-center gap-3">
              {errorKind !== 'unpublished' && (
                <button
                  type="button"
                  onClick={loadPolicy}
                  disabled={loading}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-btn-primary hover:bg-primary-hover text-white text-xs sm:text-sm font-semibold transition-colors cursor-pointer disabled:opacity-60 disabled:cursor-not-allowed"
                >
                  <RotateCw className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Retry</span>
                </button>
              )}
              <Link
                to="/"
                className={
                  errorKind === 'unpublished'
                    ? 'px-4 py-2 rounded-lg bg-btn-primary hover:bg-primary-hover text-white text-xs sm:text-sm font-semibold transition-colors'
                    : 'px-4 py-2 rounded-lg border border-border-subtle bg-canvas-main hover:bg-canvas-lavender text-text-primary text-xs sm:text-sm font-semibold transition-colors'
                }
              >
                Return Home
              </Link>
              <Link
                to={siblingPath}
                className="px-4 py-2 rounded-lg border border-border-subtle bg-canvas-main hover:bg-canvas-lavender text-text-primary text-xs sm:text-sm font-semibold transition-colors"
              >
                View {siblingLabel}
              </Link>
            </div>
          </section>
        ) : (
          <article className="bg-surface-card rounded-2xl border border-border-subtle shadow-xs overflow-hidden">
            <div className="p-6 sm:p-8 border-b border-border-subtle bg-surface-container/30 space-y-4">
              <div className="flex flex-wrap items-center gap-2.5">
                <div className="w-10 h-10 rounded-xl bg-btn-primary/10 text-btn-primary flex items-center justify-center">
                  {isTerms ? (
                    <FileText className="w-5 h-5" aria-hidden="true" />
                  ) : (
                    <Shield className="w-5 h-5" aria-hidden="true" />
                  )}
                </div>
                <div>
                  <span className="inline-block text-[11px] font-semibold uppercase tracking-wider text-btn-primary">
                    {policy.product || 'Live Workspace'} Legal Documentation
                  </span>
                  <h1 className="font-headline text-2xl sm:text-3xl font-bold text-text-primary tracking-tight">
                    {policy.title}
                  </h1>
                </div>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 pt-2 text-xs">
                <div className="p-3 rounded-xl bg-canvas-main border border-border-subtle">
                  <span className="text-text-muted block mb-0.5">Version</span>
                  <span className="font-semibold text-text-primary">v{policy.version}</span>
                </div>
                <div className="p-3 rounded-xl bg-canvas-main border border-border-subtle">
                  <span className="text-text-muted flex items-center gap-1 mb-0.5">
                    <Calendar className="w-3.5 h-3.5" aria-hidden="true" />
                    Effective Date
                  </span>
                  <span className="font-semibold text-text-primary">{policy.effective_date}</span>
                </div>
                <div className="p-3 rounded-xl bg-canvas-main border border-border-subtle">
                  <span className="text-text-muted flex items-center gap-1 mb-0.5">
                    <Building2 className="w-3.5 h-3.5" aria-hidden="true" />
                    Service Provider
                  </span>
                  <span className="font-semibold text-text-primary break-words">{policy.company_name}</span>
                </div>
                <div className="p-3 rounded-xl bg-canvas-main border border-border-subtle">
                  <span className="text-text-muted flex items-center gap-1 mb-0.5">
                    <Mail className="w-3.5 h-3.5" aria-hidden="true" />
                    Official Contact
                  </span>
                  <a
                    href={`mailto:${policy.contact_email}`}
                    className="font-semibold text-btn-primary hover:underline break-all"
                  >
                    {policy.contact_email}
                  </a>
                </div>
              </div>

              {isTerms && (policy.governing_law || policy.jurisdiction) && (
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text-secondary pt-1">
                  {policy.governing_law && (
                    <div className="inline-flex items-center gap-1.5">
                      <Scale className="w-3.5 h-3.5 text-btn-primary" aria-hidden="true" />
                      <span>Governing Law: <strong className="text-text-primary">{policy.governing_law}</strong></span>
                    </div>
                  )}
                  {policy.jurisdiction && (
                    <div className="inline-flex items-center gap-1.5">
                      <Scale className="w-3.5 h-3.5 text-btn-primary" aria-hidden="true" />
                      <span>Governing Jurisdiction: <strong className="text-text-primary">{policy.jurisdiction}</strong></span>
                    </div>
                  )}
                </div>
              )}
            </div>

            <div className="p-6 sm:p-8 space-y-8">
              {(policy.sections || []).map((section) => (
                <section key={section.number} className="space-y-3">
                  <h2 className="font-headline text-lg font-bold text-text-primary">
                    {section.number}. {section.heading}
                  </h2>
                  <div className="space-y-2.5 text-sm text-text-secondary leading-relaxed">
                    {(section.blocks || []).map((blk, idx) => {
                      if (blk.type === 'subheading') {
                        return (
                          <h3 key={idx} className="font-semibold text-text-primary text-sm pt-2">
                            {blk.text}
                          </h3>
                        );
                      }
                      if (blk.type === 'list') {
                        return (
                          <ul key={idx} className="list-disc pl-5 space-y-1.5">
                            {(blk.items || []).map((item, itemIdx) => (
                              <li key={itemIdx}>{item}</li>
                            ))}
                          </ul>
                        );
                      }
                      return (
                        <p key={idx} className="whitespace-pre-line">
                          {blk.text}
                        </p>
                      );
                    })}
                  </div>
                </section>
              ))}
            </div>
          </article>
        )}
      </main>
    </div>
  );
};

export default LegalPolicyPage;
