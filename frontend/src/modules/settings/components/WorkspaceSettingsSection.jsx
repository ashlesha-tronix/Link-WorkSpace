import React, { useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  AlertTriangle,
  Building2,
  Calendar,
  CheckCircle2,
  Clock,
  LifeBuoy,
  Mail,
  RefreshCw,
  Save,
  ShieldAlert,
  Trash2,
  Upload,
} from 'lucide-react';
import { resolveApiUrl } from '../../../utils/apiUrl';
import {
  WORKSPACE_INDUSTRY_OPTIONS,
  WORKSPACE_SCHEDULE_OPTIONS,
  WORKSPACE_SIZE_OPTIONS,
  WORKSPACE_TIMEZONE_OPTIONS,
  getOrganizationInitials,
  validateLogoFile,
  validateWorkspaceSettingsForm,
} from '../utils/workspaceSettingsValidation';

const formatTimeInTz = (date, tz) => {
  try {
    return new Intl.DateTimeFormat('en-US', {
      timeZone: tz || 'UTC',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: true,
      timeZoneName: 'short',
    }).format(date);
  } catch {
    return date.toLocaleTimeString();
  }
};

const formatDateLabel = (iso) => {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  return parsed.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
};

const formatPlanLabel = (plan) => {
  if (!plan || typeof plan !== 'string') return null;
  return plan
    .trim()
    .split(/[\s_-]+/)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1).toLowerCase())
    .join(' ');
};

export const WorkspaceSettingsSection = ({
  isActive,
  settingsData,
  form,
  onFormChange,
  isDirty,
  canEdit,
  canEditSupportEmail = false,
  loading,
  loadError,
  saving,
  saveError,
  logoUploading,
  onRetryLoad,
  onSave,
  onDiscard,
  onUploadLogo,
  onDeleteLogo,
}) => {
  const fileInputRef = useRef(null);
  const [touched, setTouched] = useState({});
  const [logoError, setLogoError] = useState(null);
  const [logoImgFailed, setLogoImgFailed] = useState(false);

  const validation = useMemo(() => validateWorkspaceSettingsForm(form), [form]);

  const timezoneOptions = useMemo(() => {
    const currentTz = form?.timezone;
    if (currentTz && !WORKSPACE_TIMEZONE_OPTIONS.includes(currentTz)) {
      return [currentTz, ...WORKSPACE_TIMEZONE_OPTIONS];
    }
    return WORKSPACE_TIMEZONE_OPTIONS;
  }, [form?.timezone]);

  const handleFieldChange = (field, value) => {
    setTouched((prev) => ({ ...prev, [field]: true }));
    onFormChange(field, value);
  };

  const handleIndustryChange = (value) => {
    setTouched((prev) => ({ ...prev, industry: true }));
    onFormChange('industry', value);
    if (value !== 'other') {
      onFormChange('industry_other', '');
    }
  };

  const handleLogoFileSelected = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file || !canEdit) return;

    const err = validateLogoFile(file);
    if (err) {
      setLogoError(err);
      return;
    }

    setLogoError(null);
    setLogoImgFailed(false);
    await onUploadLogo(file, (message) => setLogoError(message));
  };

  const handleRemoveLogoClick = async () => {
    if (!canEdit || logoUploading) return;
    setLogoError(null);
    await onDeleteLogo((message) => setLogoError(message));
  };

  const handleSubmit = (e) => {
    e.preventDefault();
    setTouched({
      name: true,
      slug: true,
      industry: true,
      industry_other: true,
      timezone: true,
      working_schedule: true,
      support_email: true,
    });
    if (!canEdit || !validation.isValid) return;
    onSave();
  };

  const resolvedLogoUrl = settingsData?.logo_path ? resolveApiUrl(settingsData.logo_path) : null;
  const initials = getOrganizationInitials(form?.name || settingsData?.name || '');
  const planLabel = formatPlanLabel(settingsData?.plan);
  const createdLabel = formatDateLabel(settingsData?.created_at);
  const updatedLabel = formatDateLabel(settingsData?.updated_at);
  const activeMembersCount =
    typeof settingsData?.active_members_count === 'number' ? settingsData.active_members_count : null;

  return (
    <section
      className={`bg-white dark:bg-[#1a1b32] rounded-2xl p-6 lg:p-8 border border-[#E5E5EF] dark:border-[#2e2f41] shadow-xs flex flex-col space-y-6 ${
        !isActive ? 'hidden' : ''
      }`}
      id="workspace-section"
      aria-labelledby="workspace-settings-heading"
    >
      {/* Header & Dynamic Sync Status Banner */}
      <div className="flex flex-col md:flex-row md:items-start justify-between gap-4">
        <div className="max-w-3xl">
          <h2
            id="workspace-settings-heading"
            className="text-xl font-bold text-[#141529] dark:text-white tracking-tight"
          >
            Workspace Settings
          </h2>
          <p className="text-sm text-[#5C5C70] dark:text-[#a0a0b8] mt-1">
            Configure workspace identity, branding, and timezone defaults across your organization.
          </p>
        </div>

        <div className="flex items-center gap-2 bg-[#F5F4FC] dark:bg-[#242542] px-3.5 py-1.5 rounded-lg text-xs font-semibold text-[#5C5C70] dark:text-[#cabeff] self-start">
          {loading ? (
            <>
              <RefreshCw className="w-3.5 h-3.5 animate-spin text-[#6040F0]" />
              <span>Loading workspace...</span>
            </>
          ) : saving || logoUploading ? (
            <>
              <RefreshCw className="w-3.5 h-3.5 animate-spin text-[#6040F0]" />
              <span>Saving changes...</span>
            </>
          ) : loadError ? (
            <>
              <AlertCircle className="w-3.5 h-3.5 text-[#F55354]" />
              <span className="text-[#F55354]">Sync failed</span>
            </>
          ) : isDirty ? (
            <>
              <span className="w-2 h-2 rounded-full bg-[#F8A040]" />
              <span>Unsaved changes</span>
            </>
          ) : (
            <>
              <CheckCircle2 className="w-3.5 h-3.5 text-[#28C078]" />
              <span>{updatedLabel ? `Synced • ${updatedLabel}` : 'Synced'}</span>
            </>
          )}
        </div>
      </div>

      {/* Role Permission Banner */}
      {!loading && !loadError && !canEdit && (
        <div className="flex items-center gap-2.5 px-4 py-3 rounded-xl bg-amber-500/10 border border-amber-500/20 text-amber-700 dark:text-amber-400 text-xs font-semibold">
          <ShieldAlert className="w-4 h-4 shrink-0" />
          <span>
            Read-Only View: Only workspace Owners and Admins can modify workspace identity and chronology settings. Controls are disabled.
          </span>
        </div>
      )}

      {/* Loading State */}
      {loading ? (
        <div className="space-y-6 animate-pulse" data-testid="workspace-settings-loading">
          <div className="bg-[#F9F9FB] dark:bg-[#141529] rounded-xl p-6 border border-[#E5E5EF] dark:border-[#2e2f41] space-y-4">
            <div className="h-5 w-44 rounded bg-[#E5E5EF] dark:bg-[#2e2f41]" />
            <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
              <div className="flex items-center gap-4">
                <div className="w-20 h-20 rounded-2xl bg-[#E5E5EF] dark:bg-[#2e2f41]" />
                <div className="space-y-2 flex-1">
                  <div className="h-9 w-32 rounded-lg bg-[#E5E5EF] dark:bg-[#2e2f41]" />
                  <div className="h-7 w-20 rounded-lg bg-[#E5E5EF] dark:bg-[#2e2f41]" />
                </div>
              </div>
              <div className="md:col-span-2 space-y-4">
                <div className="h-10 w-full rounded-lg bg-[#E5E5EF] dark:bg-[#2e2f41]" />
                <div className="h-10 w-full rounded-lg bg-[#E5E5EF] dark:bg-[#2e2f41]" />
              </div>
            </div>
          </div>
          <div className="bg-[#F9F9FB] dark:bg-[#141529] rounded-xl p-6 border border-[#E5E5EF] dark:border-[#2e2f41] space-y-4">
            <div className="h-5 w-52 rounded bg-[#E5E5EF] dark:bg-[#2e2f41]" />
            <div className="h-10 w-full max-w-xl rounded-lg bg-[#E5E5EF] dark:bg-[#2e2f41]" />
            <div className="h-20 w-full rounded-xl bg-[#E5E5EF] dark:bg-[#2e2f41]" />
          </div>
        </div>
      ) : loadError ? (
        /* Error State */
        <div
          className="bg-[#ffdad6]/30 dark:bg-[#93000a]/20 border border-[#F55354]/40 rounded-2xl p-8 flex flex-col items-center text-center max-w-2xl mx-auto my-4 space-y-4"
          role="alert"
        >
          <div className="w-14 h-14 rounded-2xl bg-[#F55354]/10 flex items-center justify-center text-[#F55354]">
            <AlertCircle className="w-7 h-7" />
          </div>
          <div className="space-y-1.5">
            <h3 className="text-lg font-bold text-[#141529] dark:text-white">
              Unable to Load Workspace Settings
            </h3>
            <p className="text-sm text-[#5C5C70] dark:text-[#a0a0b8] max-w-md">{loadError}</p>
          </div>
          <button
            type="button"
            onClick={onRetryLoad}
            className="px-5 py-2 bg-[#6040F0] hover:bg-[#5639D8] text-white rounded-xl text-sm font-bold shadow-xs transition-all flex items-center gap-2 cursor-pointer"
          >
            <RefreshCw className="w-4 h-4" />
            <span>Retry</span>
          </button>
        </div>
      ) : !settingsData || !form ? (
        /* Empty State */
        <div className="bg-[#F9F9FB] dark:bg-[#141529] rounded-2xl p-10 border border-[#E5E5EF] dark:border-[#2e2f41] flex flex-col items-center text-center max-w-2xl mx-auto my-4 space-y-4">
          <div className="w-14 h-14 rounded-2xl bg-[#eeecff] dark:bg-[#2e2f41] flex items-center justify-center text-[#6040F0]">
            <Building2 className="w-7 h-7" />
          </div>
          <div className="space-y-1.5">
            <h3 className="text-lg font-bold text-[#141529] dark:text-white">
              No Workspace Configuration Found
            </h3>
            <p className="text-sm text-[#5C5C70] dark:text-[#a0a0b8] max-w-md">
              We could not locate persisted workspace settings for your active organization.
            </p>
          </div>
          <button
            type="button"
            onClick={onRetryLoad}
            className="px-5 py-2 bg-[#6040F0] hover:bg-[#5639D8] text-white rounded-xl text-sm font-bold shadow-xs transition-all flex items-center gap-2 cursor-pointer"
          >
            <RefreshCw className="w-4 h-4" />
            <span>Reload Workspace</span>
          </button>
        </div>
      ) : (
        <form onSubmit={handleSubmit} className="space-y-6" noValidate>
          {/* Save Error Banner */}
          {saveError && (
            <div
              className="bg-[#ffdad6]/40 dark:bg-[#93000a]/20 border border-[#F55354]/40 p-4 rounded-xl flex items-start gap-3"
              role="alert"
            >
              <AlertCircle className="w-5 h-5 text-[#F55354] shrink-0 mt-0.5" />
              <div>
                <h4 className="text-xs font-bold text-[#93000a] dark:text-[#ffb4ab] uppercase tracking-wider">
                  Unable to Save Changes
                </h4>
                <p className="text-xs text-[#93000a] dark:text-[#ffb4ab] mt-0.5">{saveError}</p>
              </div>
            </div>
          )}

          {/* CARD 1: Workspace Identity */}
          <div className="bg-[#F9F9FB] dark:bg-[#141529] rounded-xl p-5 lg:p-6 border border-[#E5E5EF] dark:border-[#2e2f41] flex flex-col space-y-5">
            <div className="flex items-center gap-2">
              <Building2 className="w-5 h-5 text-[#6040F0]" />
              <h3 className="text-base font-bold text-[#141529] dark:text-white">
                Workspace Identity
              </h3>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-3 gap-6 items-start">
              {/* Logo Preview & Upload */}
              <div className="flex flex-col space-y-3 bg-white dark:bg-[#1a1b32] rounded-xl p-4 border border-[#E5E5EF] dark:border-[#2e2f41]">
                <label className="text-xs font-bold text-[#9C9CA9] uppercase tracking-wider">
                  Workspace Emblem
                </label>

                <div className="flex items-center gap-4">
                  <div className="w-20 h-20 rounded-2xl bg-gradient-to-br from-[#6848E8] to-[#4F28CF] flex items-center justify-center text-white text-2xl font-extrabold shadow-md ring-4 ring-[#F5F4FC] dark:ring-[#242542] overflow-hidden shrink-0">
                    {resolvedLogoUrl && !logoImgFailed ? (
                      <img
                        src={resolvedLogoUrl}
                        alt={settingsData.name || 'Workspace logo'}
                        className="w-full h-full object-cover"
                        onError={() => setLogoImgFailed(true)}
                      />
                    ) : (
                      <span>{initials || 'LW'}</span>
                    )}
                  </div>

                  <div className="flex flex-col gap-2">
                    <input
                      ref={fileInputRef}
                      type="file"
                      accept="image/png,image/jpeg,image/webp"
                      onChange={handleLogoFileSelected}
                      disabled={!canEdit || logoUploading}
                      className="hidden"
                      aria-label="Upload workspace logo"
                    />
                    <button
                      type="button"
                      disabled={!canEdit || logoUploading}
                      onClick={() => fileInputRef.current?.click()}
                      className="h-9 px-3.5 bg-[#F5F4FC] dark:bg-[#242542] hover:bg-[#eeecff] dark:hover:bg-[#2e2f41] disabled:opacity-50 text-[#6040F0] dark:text-[#cabeff] text-xs font-bold rounded-lg transition-colors flex items-center gap-1.5 cursor-pointer"
                    >
                      <Upload className="w-3.5 h-3.5" />
                      <span>{logoUploading ? 'Uploading...' : resolvedLogoUrl ? 'Change Logo' : 'Upload Logo'}</span>
                    </button>

                    {resolvedLogoUrl && (
                      <button
                        type="button"
                        disabled={!canEdit || logoUploading}
                        onClick={handleRemoveLogoClick}
                        className="h-8 px-2 text-xs font-semibold text-[#9C9CA9] hover:text-[#F55354] disabled:opacity-50 rounded-lg transition-colors text-left flex items-center gap-1 cursor-pointer"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                        <span>Remove</span>
                      </button>
                    )}
                  </div>
                </div>

                <p className="text-xs text-[#9C9CA9]">
                  Accepts PNG, JPG, or WEBP up to 2MB (Recommended 512x512).
                </p>

                {logoError && (
                  <p className="text-xs font-medium text-[#F55354]" role="alert">
                    {logoError}
                  </p>
                )}
              </div>

              {/* Display Name, Slug, Industry, Size & Organization Summary */}
              <div className="lg:col-span-2 flex flex-col space-y-4">
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  {/* Workspace Display Name */}
                  <div className="flex flex-col space-y-1.5">
                    <label
                      htmlFor="workspace-display-name"
                      className="text-xs font-bold text-[#141529] dark:text-white"
                    >
                      Workspace Display Name
                    </label>
                    <input
                      id="workspace-display-name"
                      type="text"
                      disabled={!canEdit || saving}
                      value={form.name}
                      onChange={(e) => handleFieldChange('name', e.target.value)}
                      onBlur={() => setTouched((prev) => ({ ...prev, name: true }))}
                      placeholder="Organization name"
                      className={`h-10 px-3.5 bg-white dark:bg-[#1a1b32] rounded-lg text-sm font-medium text-[#141529] dark:text-white border ${
                        touched.name && validation.errors.name
                          ? 'border-[#F55354] focus:ring-[#F55354]'
                          : 'border-[#E5E5EF] dark:border-[#2e2f41] focus:ring-[#6040F0]'
                      } focus:outline-none focus:ring-2 disabled:opacity-60`}
                    />
                    {touched.name && validation.errors.name ? (
                      <span className="text-xs text-[#F55354] font-medium">{validation.errors.name}</span>
                    ) : (
                      <span className="text-xs text-[#9C9CA9]">
                        Canonical organization name displayed across your workspace.
                      </span>
                    )}
                  </div>

                  {/* Workspace URL Slug */}
                  <div className="flex flex-col space-y-1.5">
                    <label
                      htmlFor="workspace-slug"
                      className="text-xs font-bold text-[#141529] dark:text-white"
                    >
                      Workspace Slug
                    </label>
                    <input
                      id="workspace-slug"
                      type="text"
                      disabled={!canEdit || saving}
                      value={form.slug}
                      onChange={(e) => handleFieldChange('slug', e.target.value.toLowerCase())}
                      onBlur={() => setTouched((prev) => ({ ...prev, slug: true }))}
                      placeholder="organization-slug"
                      className={`h-10 px-3.5 bg-white dark:bg-[#1a1b32] rounded-lg text-sm font-mono text-[#141529] dark:text-white border ${
                        touched.slug && validation.errors.slug
                          ? 'border-[#F55354] focus:ring-[#F55354]'
                          : 'border-[#E5E5EF] dark:border-[#2e2f41] focus:ring-[#6040F0]'
                      } focus:outline-none focus:ring-2 disabled:opacity-60`}
                    />
                    {touched.slug && validation.errors.slug ? (
                      <span className="text-xs text-[#F55354] font-medium">{validation.errors.slug}</span>
                    ) : (
                      <span className="text-xs text-[#9C9CA9]">
                        Unique tenant identifier used in workspace references.
                      </span>
                    )}
                  </div>
                </div>

                {/* Industry & Size Range */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  <div className="flex flex-col space-y-1.5">
                    <label
                      htmlFor="workspace-industry"
                      className="text-xs font-bold text-[#141529] dark:text-white"
                    >
                      Industry
                    </label>
                    <select
                      id="workspace-industry"
                      disabled={!canEdit || saving}
                      value={form.industry || ''}
                      onChange={(e) => handleIndustryChange(e.target.value)}
                      className="h-10 px-3 bg-white dark:bg-[#1a1b32] rounded-lg text-sm font-medium text-[#141529] dark:text-white border border-[#E5E5EF] dark:border-[#2e2f41] focus:outline-none focus:ring-2 focus:ring-[#6040F0] disabled:opacity-60"
                    >
                      <option value="">Not specified</option>
                      {WORKSPACE_INDUSTRY_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>

                  <div className="flex flex-col space-y-1.5">
                    <label
                      htmlFor="workspace-size-range"
                      className="text-xs font-bold text-[#141529] dark:text-white"
                    >
                      Organization Size
                    </label>
                    <select
                      id="workspace-size-range"
                      disabled={!canEdit || saving}
                      value={form.size_range || ''}
                      onChange={(e) => handleFieldChange('size_range', e.target.value)}
                      className="h-10 px-3 bg-white dark:bg-[#1a1b32] rounded-lg text-sm font-medium text-[#141529] dark:text-white border border-[#E5E5EF] dark:border-[#2e2f41] focus:outline-none focus:ring-2 focus:ring-[#6040F0] disabled:opacity-60"
                    >
                      <option value="">Not specified</option>
                      {WORKSPACE_SIZE_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* Conditional Industry Other Input */}
                {(form.industry || '').toLowerCase() === 'other' && (
                  <div className="flex flex-col space-y-1.5">
                    <label
                      htmlFor="workspace-industry-other"
                      className="text-xs font-bold text-[#141529] dark:text-white"
                    >
                      Specify Industry
                    </label>
                    <input
                      id="workspace-industry-other"
                      type="text"
                      disabled={!canEdit || saving}
                      value={form.industry_other || ''}
                      onChange={(e) => handleFieldChange('industry_other', e.target.value)}
                      onBlur={() => setTouched((prev) => ({ ...prev, industry_other: true }))}
                      placeholder="e.g. Energy & Utilities"
                      className={`h-10 px-3.5 bg-white dark:bg-[#1a1b32] rounded-lg text-sm font-medium text-[#141529] dark:text-white border ${
                        touched.industry_other && validation.errors.industry_other
                          ? 'border-[#F55354] focus:ring-[#F55354]'
                          : 'border-[#E5E5EF] dark:border-[#2e2f41] focus:ring-[#6040F0]'
                      } focus:outline-none focus:ring-2 disabled:opacity-60`}
                    />
                    {touched.industry_other && validation.errors.industry_other && (
                      <span className="text-xs text-[#F55354] font-medium">
                        {validation.errors.industry_other}
                      </span>
                    )}
                  </div>
                )}

                {/* Real Organization Metadata Summary Card */}
                <div className="flex flex-col gap-2 p-4 bg-white dark:bg-[#1a1b32] rounded-xl border border-[#E5E5EF] dark:border-[#2e2f41]">
                  <span className="text-xs font-bold text-[#9C9CA9] uppercase tracking-wider">
                    Organization Record
                  </span>
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex flex-wrap items-center gap-2 text-sm font-semibold text-[#141529] dark:text-white">
                      <span>{settingsData.name}</span>
                      {planLabel && (
                        <span className="px-2.5 py-0.5 rounded-full bg-[#eeecff] dark:bg-[#2e2f41] text-[#6040F0] text-xs font-bold">
                          {planLabel}
                        </span>
                      )}
                      {createdLabel && (
                        <span className="text-xs font-normal text-[#9C9CA9]">
                          Created {createdLabel}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      {activeMembersCount !== null && (
                        <span className="px-2.5 py-0.5 rounded-full bg-[#28C078]/10 text-[#28C078] text-xs font-bold">
                          {activeMembersCount} Active {activeMembersCount === 1 ? 'Member' : 'Members'}
                        </span>
                      )}
                      <span className="px-2.5 py-0.5 rounded-full bg-[#F5F4FC] dark:bg-[#242542] text-[#5C5C70] dark:text-[#cabeff] font-mono text-xs">
                        {settingsData.organization_id}
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          {/* CARD 2: Timezone & Chronology Defaults */}
          <div className="bg-[#F9F9FB] dark:bg-[#141529] rounded-xl p-5 lg:p-6 border border-[#E5E5EF] dark:border-[#2e2f41] flex flex-col space-y-5">
            <div className="flex items-center gap-2">
              <Clock className="w-5 h-5 text-[#6040F0]" />
              <h3 className="text-base font-bold text-[#141529] dark:text-white">
                Timezone &amp; Chronology Defaults
              </h3>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
              {/* Primary Workspace Timezone */}
              <div className="flex flex-col space-y-2 bg-white dark:bg-[#1a1b32] rounded-xl p-4 border border-[#E5E5EF] dark:border-[#2e2f41]">
                <label
                  htmlFor="workspace-timezone-select"
                  className="text-xs font-bold text-[#141529] dark:text-white"
                >
                  Primary Workspace Timezone
                </label>
                <select
                  id="workspace-timezone-select"
                  disabled={!canEdit || saving}
                  value={form.timezone}
                  onChange={(e) => handleFieldChange('timezone', e.target.value)}
                  className="w-full h-10 px-3 bg-[#F9F9FB] dark:bg-[#141529] rounded-lg text-sm font-semibold text-[#141529] dark:text-white border border-[#E5E5EF] dark:border-[#2e2f41] focus:outline-none focus:ring-2 focus:ring-[#6040F0] disabled:opacity-60 cursor-pointer"
                >
                  {timezoneOptions.map((tz) => (
                    <option key={tz} value={tz}>
                      {tz}
                    </option>
                  ))}
                </select>
                {touched.timezone && validation.errors.timezone && (
                  <span className="text-xs text-[#F55354] font-medium">{validation.errors.timezone}</span>
                )}
                <div className="flex items-center gap-1.5 text-xs text-[#9C9CA9] pt-1">
                  <Clock className="w-3.5 h-3.5" />
                  <span>Current Time: {formatTimeInTz(new Date(), form.timezone)}</span>
                </div>
              </div>

              {/* Default Working Schedule */}
              <div className="flex flex-col space-y-2 bg-white dark:bg-[#1a1b32] rounded-xl p-4 border border-[#E5E5EF] dark:border-[#2e2f41]">
                <div className="flex items-center gap-1.5">
                  <Calendar className="w-4 h-4 text-[#6040F0]" />
                  <label className="text-xs font-bold text-[#141529] dark:text-white">
                    Default Working Schedule
                  </label>
                </div>
                <div className="space-y-2 pt-1">
                  {WORKSPACE_SCHEDULE_OPTIONS.map((opt) => (
                    <label
                      key={opt.value}
                      className={`flex items-start gap-2.5 ${canEdit ? 'cursor-pointer' : 'cursor-default'}`}
                    >
                      <input
                        type="radio"
                        name="workspace_working_schedule"
                        disabled={!canEdit || saving}
                        checked={form.working_schedule === opt.value}
                        onChange={() => handleFieldChange('working_schedule', opt.value)}
                        className="mt-1 accent-[#6040F0]"
                      />
                      <div>
                        <span className="text-sm font-semibold text-[#141529] dark:text-white block">
                          {opt.label}
                        </span>
                        <span className="text-xs text-[#9C9CA9]">{opt.description}</span>
                      </div>
                    </label>
                  ))}
                </div>
              </div>
            </div>

            {/* Critical Governance Impact Banner */}
            <div className="p-4 rounded-xl bg-[#eeecff]/60 dark:bg-[#242542] border border-[#6040F0]/20 flex items-start gap-3">
              <AlertTriangle className="w-5 h-5 text-[#F8A040] shrink-0 mt-0.5" />
              <div className="space-y-0.5">
                <span className="text-xs font-bold text-[#141529] dark:text-white block">
                  Critical Governance Impact
                </span>
                <p className="text-xs text-[#5C5C70] dark:text-[#a0a0b8] leading-relaxed">
                  Timezone and working schedule defaults alter contractual SLA countdown timers, ticket audit stamps, MTTR calculations, and escalation schedules across all members in this organization.
                </p>
              </div>
            </div>
          </div>

          {/* CARD 3: Organization Support */}
          <div
            id="organization-support-card"
            className="bg-[#F9F9FB] dark:bg-[#141529] rounded-xl p-5 lg:p-6 border border-[#E5E5EF] dark:border-[#2e2f41] flex flex-col space-y-4"
          >
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <LifeBuoy className="w-5 h-5 text-[#6040F0]" />
                <h3 className="text-base font-bold text-[#141529] dark:text-white">
                  Organization Support
                </h3>
              </div>
              <span className="px-2.5 py-0.5 rounded-full bg-[#eeecff] dark:bg-[#2e2f41] text-[#6040F0] dark:text-[#cabeff] text-[11px] font-bold self-start sm:self-auto">
                Owner Only
              </span>
            </div>

            <div className="bg-white dark:bg-[#1a1b32] rounded-xl p-4 border border-[#E5E5EF] dark:border-[#2e2f41] space-y-2.5">
              <div className="flex items-center justify-between gap-2">
                <label
                  htmlFor="workspace-support-email"
                  className="text-xs font-bold text-[#141529] dark:text-white"
                >
                  Organization Support Email
                </label>
                {canEditSupportEmail && !saving && Boolean((form.support_email || '').trim()) && (
                  <button
                    type="button"
                    onClick={() => handleFieldChange('support_email', '')}
                    className="text-xs font-semibold text-[#F55354] hover:underline cursor-pointer"
                  >
                    Remove Email
                  </button>
                )}
              </div>

              <div className="relative">
                <Mail className="w-4 h-4 text-[#9C9CA9] absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  id="workspace-support-email"
                  type="email"
                  disabled={!canEditSupportEmail || saving}
                  value={form.support_email || ''}
                  onChange={(e) => handleFieldChange('support_email', e.target.value)}
                  onBlur={() => setTouched((prev) => ({ ...prev, support_email: true }))}
                  placeholder="e.g. support@yourcompany.com"
                  className={`w-full h-10 pl-9 pr-3.5 bg-[#F9F9FB] dark:bg-[#141529] rounded-lg text-sm font-medium text-[#141529] dark:text-white border ${
                    touched.support_email && validation.errors.support_email
                      ? 'border-[#F55354] focus:ring-[#F55354]'
                      : 'border-[#E5E5EF] dark:border-[#2e2f41] focus:ring-[#6040F0]'
                  } focus:outline-none focus:ring-2 disabled:opacity-60`}
                />
              </div>

              {touched.support_email && validation.errors.support_email && (
                <span className="text-xs text-[#F55354] font-medium block">
                  {validation.errors.support_email}
                </span>
              )}

              <p className="text-xs text-[#5C5C70] dark:text-[#a0a0b8] leading-relaxed">
                {!canEditSupportEmail
                  ? 'Only the organization owner can add, edit, or remove the organization support email.'
                  : !(form.support_email || '').trim()
                  ? 'No organization support email configured. Members who select Organization Support in Help & Support will be asked to contact their workspace administrator.'
                  : 'Organization Support requests from workspace members (permissions, project access, membership, role changes) route exclusively to this email.'}
              </p>
            </div>
          </div>

          {/* Dedicated Footer Actions */}
          <div className="flex flex-col sm:flex-row items-center justify-between gap-4 pt-4 border-t border-[#E5E5EF] dark:border-[#2e2f41]">
            <div className="flex items-center gap-3 w-full sm:w-auto">
              {isDirty && canEdit && (
                <button
                  type="button"
                  onClick={onDiscard}
                  disabled={saving}
                  className="px-4 py-2 bg-[#F5F4FC] dark:bg-[#242542] hover:bg-[#eeecff] dark:hover:bg-[#2e2f41] text-[#5C5C70] dark:text-[#cabeff] rounded-lg text-xs font-semibold transition-all cursor-pointer disabled:opacity-50"
                >
                  Discard Changes
                </button>
              )}
            </div>

            <div className="flex items-center gap-3 w-full sm:w-auto justify-end">
              {isDirty && (
                <span className="text-xs text-amber-600 dark:text-amber-400 font-medium">
                  Unsaved changes
                </span>
              )}
              {canEdit && (
                <button
                  type="submit"
                  disabled={saving || !isDirty || !validation.isValid}
                  className="px-6 py-2 bg-[#6040F0] hover:bg-[#5639D8] disabled:opacity-50 text-white rounded-lg text-sm font-bold shadow-sm transition-all flex items-center gap-2 cursor-pointer"
                >
                  <Save className="w-4 h-4" />
                  <span>{saving ? 'Saving...' : 'Save Changes'}</span>
                </button>
              )}
            </div>
          </div>
        </form>
      )}
    </section>
  );
};

export default WorkspaceSettingsSection;
