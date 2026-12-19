import React, { useState, useEffect, useRef } from 'react';
import {
  LifeBuoy,
  Keyboard,
  BookOpen,
  Mail,
  Activity,
  Send,
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
  ExternalLink,
  Wrench,
  Building2,
} from 'lucide-react';
import Modal from '../../modules/design-system/components/Modal';
import { supportService } from '../../services/api';
import pkg from '../../../package.json';

const SUPPORT_TYPES = [
  {
    id: 'technical',
    label: 'Technical Support',
    description: 'Application bugs, crashes, login issues, performance issues, broken functionality, and feature requests.',
    icon: Wrench,
  },
  {
    id: 'organization',
    label: 'Organization Support',
    description: 'Workspace permissions, project access, membership, role changes, and internal organizational assistance.',
    icon: Building2,
  },
];

const CATEGORIES_BY_TYPE = {
  technical: [
    { value: 'bug', label: 'Bug Report' },
    { value: 'crash', label: 'Application Crash' },
    { value: 'login', label: 'Login & Authentication' },
    { value: 'performance', label: 'Performance Issue' },
    { value: 'broken_functionality', label: 'Broken Functionality' },
    { value: 'feature_request', label: 'Feature Request' },
    { value: 'api', label: 'API & Integrations' },
    { value: 'security', label: 'Security & Disclosure' },
  ],
  organization: [
    { value: 'permissions', label: 'Workspace Permissions' },
    { value: 'project_access', label: 'Project Access' },
    { value: 'membership', label: 'Membership & Invitations' },
    { value: 'role_change', label: 'Role Changes' },
    { value: 'internal_assistance', label: 'Internal Organizational Assistance' },
    { value: 'billing', label: 'Billing & Licenses' },
  ],
};

function describeDeliveryState(state, roleLabel) {
  switch (state) {
    case 'confirmed_delivered':
      return `${roleLabel}: Delivery confirmed.`;
    case 'provider_accepted':
      return `${roleLabel}: Email accepted by delivery provider (queued for dispatch; inbox receipt is not guaranteed).`;
    case 'failed':
    case 'queued':
      return `${roleLabel}: Email delivery could not be confirmed and is queued for automatic retry.`;
    case 'unavailable':
      return `${roleLabel}: Outbound email delivery is currently unavailable.`;
    case 'skipped_unverified':
      return `${roleLabel}: Skipped because your account email address is not verified.`;
    case 'cancelled':
      return `${roleLabel}: Delivery cancelled because the support destination changed or was removed before dispatch.`;
    default:
      return `${roleLabel}: Status recorded (${state || 'unknown'}).`;
  }
}

function extractSupportErrorMessage(err) {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  if (Array.isArray(detail) && detail.length > 0) {
    return detail.map((d) => d?.msg || String(d)).join(', ');
  }
  return err?.message || 'Failed to submit support request. Please try again.';
}

/**
 * HelpSupportModal
 * Provides Resources & Tools alongside dual-routed Help & Support submission:
 * - Technical Support (routed exclusively to backend SUPPORT_EMAIL)
 * - Organization Support (routed exclusively to requester's organization support_email)
 */
export const HelpSupportModal = ({
  isOpen,
  onClose,
  onOpenShortcuts,
  triggerRef,
}) => {
  const docsUrl = import.meta.env.VITE_DOCS_URL?.trim();
  const supportEmail = import.meta.env.VITE_SUPPORT_EMAIL?.trim();
  const statusUrl = import.meta.env.VITE_STATUS_URL?.trim();
  const appVersion = pkg.version || '1.0.0';

  const [supportType, setSupportType] = useState('technical');
  const [subject, setSubject] = useState('');
  const [category, setCategory] = useState('');
  const [message, setMessage] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitSuccess, setSubmitSuccess] = useState(null);
  const [submitError, setSubmitError] = useState(null);

  const [supportConfig, setSupportConfig] = useState(null);
  const [configLoading, setConfigLoading] = useState(false);

  const submittingRef = useRef(false);
  const idempotencyRef = useRef({ key: null, signature: '' });

  const resetFormState = () => {
    setSupportType('technical');
    setSubject('');
    setCategory('');
    setMessage('');
    setSubmitSuccess(null);
    setSubmitError(null);
    setIsSubmitting(false);
    submittingRef.current = false;
    idempotencyRef.current = { key: null, signature: '' };
  };

  useEffect(() => {
    if (!isOpen) return;
    resetFormState();

    let active = true;
    setConfigLoading(true);
    supportService
      .getConfig()
      .then((cfg) => {
        if (active) setSupportConfig(cfg || null);
      })
      .catch(() => {
        if (active) setSupportConfig(null);
      })
      .finally(() => {
        if (active) setConfigLoading(false);
      });

    return () => {
      active = false;
    };
  }, [isOpen]);

  const handleClose = () => {
    resetFormState();
    onClose?.();
  };

  const handleSupportTypeChange = (nextType) => {
    if (isSubmitting || nextType === supportType) return;
    setSupportType(nextType);
    setCategory('');
    setSubmitError(null);
    setSubmitSuccess(null);
    idempotencyRef.current = { key: null, signature: '' };
  };

  const isSelectedDeskUnavailable = Boolean(
    supportConfig &&
      ((supportType === 'technical' && !supportConfig.technical_support_available) ||
        (supportType === 'organization' && !supportConfig.organization_support_available))
  );

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (submittingRef.current || isSubmitting) return;
    setSubmitError(null);
    setSubmitSuccess(null);

    if (!subject.trim() || !category || !message.trim()) {
      setSubmitError('Please complete all required fields.');
      return;
    }

    if (supportConfig && supportType === 'organization' && !supportConfig.organization_support_available) {
      setSubmitError(
        supportConfig.brevo_configured === false
          ? 'Outbound email delivery is unavailable. Please contact your workspace administrator.'
          : 'Organization support is not configured for your workspace. Please contact your workspace administrator.'
      );
      return;
    }

    if (supportConfig && supportType === 'technical' && !supportConfig.technical_support_available) {
      setSubmitError('Technical support email delivery is currently unavailable. Please try again later.');
      return;
    }

    const basePayload = {
      support_type: supportType,
      subject: subject.trim(),
      category,
      message: message.trim(),
    };
    const sig = JSON.stringify(basePayload);
    if (!idempotencyRef.current.key || idempotencyRef.current.signature !== sig) {
      const nextKey =
        typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
          ? crypto.randomUUID()
          : `sup_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      idempotencyRef.current = { key: nextKey, signature: sig };
    }

    submittingRef.current = true;
    setIsSubmitting(true);
    try {
      const response = await supportService.createRequest(
        { ...basePayload, client_request_key: idempotencyRef.current.key },
        { headers: { 'X-Idempotency-Key': idempotencyRef.current.key } }
      );
      idempotencyRef.current = { key: null, signature: '' };
      setSubmitSuccess(response);
      setSupportType('technical');
      setSubject('');
      setCategory('');
      setMessage('');
    } catch (err) {
      setSubmitError(extractSupportErrorMessage(err));
    } finally {
      submittingRef.current = false;
      setIsSubmitting(false);
    }
  };

  const hasExternalResources = Boolean(docsUrl || supportEmail || statusUrl);
  const availableCategories = CATEGORIES_BY_TYPE[supportType] || CATEGORIES_BY_TYPE.technical;

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleClose}
      title="Help & Support"
      subtitle={`Live Workspace v${appVersion}`}
      icon={LifeBuoy}
      size="xl"
      triggerRef={triggerRef}
    >
      <div className="space-y-6">
        {/* Quick Resource & Navigation Cards */}
        <div>
          <div className="flex items-center justify-between mb-3">
            <h4 className="font-headline text-headline-sm text-text-primary text-sm font-semibold tracking-tight">
              Resources & Tools
            </h4>
            <span className="font-label text-label-sm text-text-muted">
              v{appVersion}
            </span>
          </div>

          <div
            className={`grid gap-3 ${
              hasExternalResources
                ? 'grid-cols-1 sm:grid-cols-2 lg:grid-cols-4'
                : 'grid-cols-1'
            }`}
          >
            {/* 1. Keyboard Shortcuts */}
            <button
              type="button"
              onClick={() => {
                if (onOpenShortcuts) onOpenShortcuts();
              }}
              className="p-3.5 rounded-xl bg-canvas-main hover:bg-canvas-lavender/70 border border-border-subtle transition-all duration-200 text-left flex flex-col justify-between group cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/20"
            >
              <div className="flex items-center justify-between mb-2">
                <div className="w-9 h-9 rounded-lg bg-btn-primary/10 text-btn-primary flex items-center justify-center transition-transform group-hover:scale-105">
                  <Keyboard className="w-4 h-4" />
                </div>
                <kbd className="px-2 py-0.5 text-label-sm font-label-sm font-mono text-text-muted bg-white rounded border border-border-subtle shadow-xs">
                  ?
                </kbd>
              </div>
              <div>
                <span className="font-label text-label-md text-text-primary font-semibold block group-hover:text-primary transition-colors">
                  Keyboard Shortcuts
                </span>
                <span className="font-body text-body-sm text-text-secondary text-xs line-clamp-1">
                  Productivity hotkeys &amp; cheatsheet
                </span>
              </div>
            </button>

            {/* 2. Documentation Link */}
            {docsUrl && (
              <a
                href={docsUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="p-3.5 rounded-xl bg-canvas-main hover:bg-canvas-lavender/70 border border-border-subtle transition-all duration-200 text-left flex flex-col justify-between group cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="w-9 h-9 rounded-lg bg-primary-container/15 text-primary flex items-center justify-center transition-transform group-hover:scale-105">
                    <BookOpen className="w-4 h-4" />
                  </div>
                  <ExternalLink className="w-3.5 h-3.5 text-text-muted group-hover:text-primary transition-colors" />
                </div>
                <div>
                  <span className="font-label text-label-md text-text-primary font-semibold block group-hover:text-primary transition-colors">
                    Documentation
                  </span>
                  <span className="font-body text-body-sm text-text-secondary text-xs line-clamp-1">
                    Runbooks, guides &amp; API references
                  </span>
                </div>
              </a>
            )}

            {/* 3. Contact Support Link */}
            {supportEmail && (
              <a
                href={`mailto:${supportEmail}?subject=Live%20Workspace%20Support%20Request`}
                className="p-3.5 rounded-xl bg-canvas-main hover:bg-canvas-lavender/70 border border-border-subtle transition-all duration-200 text-left flex flex-col justify-between group cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="w-9 h-9 rounded-lg bg-severity-critical/15 text-severity-critical flex items-center justify-center transition-transform group-hover:scale-105">
                    <Mail className="w-4 h-4" />
                  </div>
                  <span className="text-[11px] font-label font-medium text-text-muted truncate max-w-[80px]">
                    Email
                  </span>
                </div>
                <div>
                  <span className="font-label text-label-md text-text-primary font-semibold block group-hover:text-primary transition-colors">
                    Contact Support
                  </span>
                  <span className="font-body text-body-sm text-text-secondary text-xs truncate block" title={supportEmail}>
                    {supportEmail}
                  </span>
                </div>
              </a>
            )}

            {/* 4. System Status Link */}
            {statusUrl && (
              <a
                href={statusUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="p-3.5 rounded-xl bg-canvas-main hover:bg-canvas-lavender/70 border border-border-subtle transition-all duration-200 text-left flex flex-col justify-between group cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/20"
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="w-9 h-9 rounded-lg bg-status-resolved/15 text-status-resolved flex items-center justify-center transition-transform group-hover:scale-105">
                    <Activity className="w-4 h-4" />
                  </div>
                  <div className="flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-status-resolved/10 text-status-resolved text-[11px] font-label font-medium">
                    <span className="w-1.5 h-1.5 rounded-full bg-status-resolved animate-pulse" />
                    Status
                  </div>
                </div>
                <div>
                  <span className="font-label text-label-md text-text-primary font-semibold block group-hover:text-primary transition-colors">
                    System Status
                  </span>
                  <span className="font-body text-body-sm text-text-secondary text-xs line-clamp-1">
                    Live platform health &amp; services
                  </span>
                </div>
              </a>
            )}
          </div>
        </div>

        {/* Support Submission Form */}
        <div className="bg-canvas-main/60 rounded-xl border border-border-subtle p-5">
          <div className="flex items-center gap-3 mb-4">
            <div className="w-9 h-9 rounded-lg bg-btn-primary/10 text-btn-primary flex items-center justify-center flex-shrink-0">
              <LifeBuoy className="w-4 h-4" />
            </div>
            <div>
              <h4 className="font-headline text-headline-sm text-text-primary text-sm font-semibold tracking-tight">
                Submit a Support Request
              </h4>
              <p className="font-body text-body-sm text-text-secondary text-xs">
                Choose Technical Support for product issues or Organization Support for workspace administration
              </p>
            </div>
          </div>

          {/* Support Type Selector */}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 mb-4" role="radiogroup" aria-label="Support Type">
            {SUPPORT_TYPES.map((opt) => {
              const Icon = opt.icon;
              const selected = supportType === opt.id;
              return (
                <button
                  key={opt.id}
                  id={`support-type-${opt.id}`}
                  type="button"
                  role="radio"
                  aria-checked={selected}
                  disabled={isSubmitting}
                  onClick={() => handleSupportTypeChange(opt.id)}
                  className={`p-3 rounded-xl border text-left transition-all cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/20 disabled:opacity-50 ${
                    selected
                      ? 'bg-primary/5 border-primary shadow-xs'
                      : 'bg-surface-card border-border-subtle hover:border-primary/40'
                  }`}
                >
                  <div className="flex items-center gap-2 mb-1">
                    <Icon className={`w-4 h-4 ${selected ? 'text-primary' : 'text-text-muted'}`} />
                    <span className="font-label text-xs font-bold text-text-primary">
                      {opt.label}
                    </span>
                  </div>
                  <p className="font-body text-[11px] text-text-secondary leading-snug">
                    {opt.description}
                  </p>
                </button>
              );
            })}
          </div>

          {/* Desk Availability Notice */}
          {!configLoading && isSelectedDeskUnavailable && (
            <div
              role="status"
              className="mb-4 p-3.5 rounded-xl bg-amber-500/10 border border-amber-500/25 text-text-primary flex items-start gap-2.5"
            >
              <AlertTriangle className="w-5 h-5 text-amber-600 flex-shrink-0 mt-0.5" />
              <div className="text-xs">
                <span className="font-label font-semibold text-amber-700 dark:text-amber-400 block">
                  {supportType === 'organization'
                    ? 'Organization Support Not Configured'
                    : 'Technical Support Currently Unavailable'}
                </span>
                <span className="font-body text-text-secondary mt-0.5 block">
                  {supportType === 'organization'
                    ? supportConfig?.brevo_configured === false
                      ? 'Outbound email delivery is unavailable for your workspace. Please contact your workspace administrator.'
                      : 'No organization support email has been configured for this workspace. Please contact your workspace administrator.'
                    : 'Technical support email delivery is not available in this environment. Please try again later.'}
                </span>
              </div>
            </div>
          )}

          {/* Submission Feedback Messages */}
          {submitSuccess && (
            <div
              role="status"
              className="mb-4 p-3.5 rounded-xl bg-status-resolved/10 border border-status-resolved/20 text-text-primary flex items-start gap-2.5 animate-in fade-in duration-200"
            >
              <CheckCircle2 className="w-5 h-5 text-status-resolved flex-shrink-0 mt-0.5" />
              <div className="text-xs space-y-1">
                <span className="font-label font-semibold text-status-resolved block">
                  Support Request Recorded
                </span>
                <span className="font-body text-text-secondary block">
                  Reference ID:{' '}
                  <code className="font-mono font-bold text-text-primary">
                    {submitSuccess.reference_code || submitSuccess.id?.slice(0, 8)}
                  </code>
                </span>
                <span className="font-body text-text-secondary block">
                  {describeDeliveryState(submitSuccess.recipient_delivery_state, 'Support desk')}
                </span>
                <span className="font-body text-text-secondary block">
                  {describeDeliveryState(submitSuccess.requester_delivery_state, 'Your confirmation email')}
                </span>
              </div>
            </div>
          )}

          {submitError && (
            <div
              role="alert"
              className="mb-4 p-3.5 rounded-xl bg-error-container/30 border border-error/20 text-text-primary flex items-start gap-2.5 animate-in fade-in duration-200"
            >
              <AlertCircle className="w-5 h-5 text-error flex-shrink-0 mt-0.5" />
              <div className="text-xs">
                <span className="font-label font-semibold text-error block">
                  Submission Failed
                </span>
                <span className="font-body text-text-secondary mt-0.5 block">
                  {submitError}
                </span>
              </div>
            </div>
          )}

          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-12 gap-3">
              {/* Subject Title Input */}
              <div className="sm:col-span-8 flex flex-col gap-1.5">
                <label
                  htmlFor="support-subject"
                  className="font-label text-label-md text-text-primary text-xs font-medium"
                >
                  Subject Title <span className="text-error">*</span>
                </label>
                <input
                  id="support-subject"
                  type="text"
                  value={subject}
                  onChange={(e) => setSubject(e.target.value)}
                  placeholder={
                    supportType === 'organization'
                      ? 'e.g. Requesting project access for Q4 audit'
                      : 'e.g. Ticket detail screen throws error on load'
                  }
                  maxLength={200}
                  disabled={isSubmitting || isSelectedDeskUnavailable}
                  required
                  className="w-full h-9 px-3 rounded-lg bg-surface-card border border-border-subtle text-text-primary placeholder:text-text-muted font-body text-body-sm text-xs shadow-xs focus:outline-none focus:ring-2 focus:ring-primary-light disabled:opacity-50"
                />
              </div>

              {/* Category Dropdown */}
              <div className="sm:col-span-4 flex flex-col gap-1.5">
                <label
                  htmlFor="support-category"
                  className="font-label text-label-md text-text-primary text-xs font-medium"
                >
                  Category <span className="text-error">*</span>
                </label>
                <select
                  id="support-category"
                  value={category}
                  onChange={(e) => setCategory(e.target.value)}
                  disabled={isSubmitting || isSelectedDeskUnavailable}
                  required
                  className="w-full h-9 px-3 rounded-lg bg-surface-card border border-border-subtle text-text-primary font-body text-body-sm text-xs shadow-xs focus:outline-none focus:ring-2 focus:ring-primary-light disabled:opacity-50"
                >
                  <option value="" disabled>
                    Select category...
                  </option>
                  {availableCategories.map((cat) => (
                    <option key={cat.value} value={cat.value}>
                      {cat.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {/* Description Textarea */}
            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between">
                <label
                  htmlFor="support-message"
                  className="font-label text-label-md text-text-primary text-xs font-medium"
                >
                  Description &amp; Details <span className="text-error">*</span>
                </label>
                <span className="font-label text-label-sm text-text-muted text-[11px]">
                  {message.length} / 5000
                </span>
              </div>
              <textarea
                id="support-message"
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                placeholder="Describe your request, steps to reproduce, or assistance needed..."
                rows={3}
                maxLength={5000}
                disabled={isSubmitting || isSelectedDeskUnavailable}
                required
                className="w-full p-3 rounded-lg bg-surface-card border border-border-subtle text-text-primary placeholder:text-text-muted font-body text-body-sm text-xs shadow-xs focus:outline-none focus:ring-2 focus:ring-primary-light disabled:opacity-50 resize-y"
              />
            </div>

            {/* Submit Action & Legal Links */}
            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <div className="flex items-center gap-3 text-[11px] text-text-muted">
                <a
                  href="/terms"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="hover:text-primary hover:underline transition-colors"
                >
                  Terms &amp; Conditions
                </a>
                <span aria-hidden="true">•</span>
                <a
                  href="/privacy"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="hover:text-primary hover:underline transition-colors"
                >
                  Privacy Policy
                </a>
              </div>
              <div className="flex items-center gap-3 ml-auto">
                <button
                  type="button"
                  onClick={handleClose}
                  disabled={isSubmitting}
                  className="px-4 py-2 rounded-lg border border-border-subtle bg-surface-card hover:bg-canvas-lavender text-text-secondary hover:text-text-primary font-label text-label-md text-xs transition-colors cursor-pointer disabled:opacity-50"
                >
                  Close
                </button>
                <button
                  type="submit"
                  disabled={isSubmitting || isSelectedDeskUnavailable}
                  className="px-5 py-2 rounded-lg bg-btn-primary hover:bg-primary-hover active:bg-primary text-on-primary font-label text-label-md text-xs flex items-center gap-2 shadow-xs transition-colors cursor-pointer disabled:opacity-50"
                >
                  <Send className="w-3.5 h-3.5" />
                  <span>{isSubmitting ? 'Submitting...' : 'Submit Support Request'}</span>
                </button>
              </div>
            </div>
          </form>
        </div>
      </div>
    </Modal>
  );
};

export default HelpSupportModal;
