import { validateEmail } from '../../../utils/emailValidation';

export const WORKSPACE_INDUSTRY_OPTIONS = [
  { value: 'technology', label: 'Technology & Software' },
  { value: 'finance', label: 'Finance & Banking' },
  { value: 'healthcare', label: 'Healthcare & Life Sciences' },
  { value: 'ecommerce', label: 'E-Commerce & Retail' },
  { value: 'telecommunications', label: 'Telecommunications' },
  { value: 'manufacturing', label: 'Manufacturing' },
  { value: 'education', label: 'Education' },
  { value: 'other', label: 'Other' },
];

export const WORKSPACE_SIZE_OPTIONS = [
  { value: '1-10', label: '1 - 10 employees' },
  { value: '11-50', label: '11 - 50 employees' },
  { value: '51-200', label: '51 - 200 employees' },
  { value: '201-500', label: '201 - 500 employees' },
  { value: '501-1000', label: '501 - 1,000 employees' },
  { value: '1000+', label: '1,000+ employees' },
];

export const WORKSPACE_SCHEDULE_OPTIONS = [
  {
    value: '24x7 Continuous Tier-1 Operations',
    label: '24x7 Continuous Tier-1 Operations',
    description: 'No pause on off-hours or weekends',
  },
  {
    value: 'Standard Business Hours',
    label: 'Standard Business Hours',
    description: '08:00 - 18:00, Monday through Friday',
  },
];

export const WORKSPACE_TIMEZONE_OPTIONS = [
  'UTC',
  'America/New_York',
  'America/Chicago',
  'America/Denver',
  'America/Los_Angeles',
  'Europe/London',
  'Europe/Paris',
  'Europe/Berlin',
  'Asia/Tokyo',
  'Asia/Kolkata',
  'Asia/Singapore',
  'Australia/Sydney',
];

const SLUG_REGEX = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const INDUSTRY_OTHER_REGEX = /^[A-Za-z0-9 &/'.-]+$/;

export const MAX_LOGO_SIZE_BYTES = 2 * 1024 * 1024;
export const ALLOWED_LOGO_MIME_TYPES = ['image/png', 'image/jpeg', 'image/webp'];

/**
 * Derive up to 2 uppercase initials from an organization name.
 */
export function getOrganizationInitials(name) {
  if (!name || typeof name !== 'string') return '';
  const trimmed = name.trim();
  if (!trimmed) return '';
  const parts = trimmed.split(/\s+/);
  if (parts.length >= 2) {
    return (parts[0][0] + parts[1][0]).toUpperCase();
  }
  return trimmed.slice(0, 2).toUpperCase();
}

/**
 * Validate custom "Other" industry text using the same rules as organization onboarding.
 */
export function validateIndustryOtherInput(val) {
  if (!val || val.length === 0 || !val.trim()) {
    return 'Specify your industry is required when "Other" is selected.';
  }
  if (val.startsWith(' ') || val.endswith?.(' ') || val.endsWith(' ')) {
    return 'Industry cannot have leading or trailing spaces.';
  }
  for (let i = 0; i < val.length; i += 1) {
    const code = val.charCodeAt(i);
    if (code < 32 || (code >= 127 && code <= 159)) {
      return 'Control characters are not allowed.';
    }
  }
  if (!INDUSTRY_OTHER_REGEX.test(val)) {
    return "Industry can only contain letters, numbers, spaces, and basic punctuation (&, -, /, ', .).";
  }
  const trimmed = val.trim();
  if (trimmed.length < 2 || trimmed.length > 60) {
    return 'Industry must be between 2 and 60 characters.';
  }
  return null;
}

/**
 * Validate workspace settings form fields before submission.
 */
export function validateWorkspaceSettingsForm(form) {
  const errors = {};
  const nameRaw = typeof form?.name === 'string' ? form.name : '';
  const trimmedName = nameRaw.trim();
  if (!trimmedName) {
    errors.name = 'Workspace display name is required.';
  } else if (trimmedName.length < 2 || trimmedName.length > 100) {
    errors.name = 'Workspace display name must be between 2 and 100 characters.';
  } else {
    for (let i = 0; i < trimmedName.length; i += 1) {
      const code = trimmedName.charCodeAt(i);
      if (code < 32 || (code >= 127 && code <= 159)) {
        errors.name = 'Workspace display name cannot contain control characters.';
        break;
      }
    }
  }

  const slugRaw = typeof form?.slug === 'string' ? form.slug : '';
  const cleanSlug = slugRaw.trim().toLowerCase();
  if (!cleanSlug) {
    errors.slug = 'Workspace URL slug is required.';
  } else if (cleanSlug.length < 2 || cleanSlug.length > 100 || !SLUG_REGEX.test(cleanSlug)) {
    errors.slug = 'Slug must be 2–100 characters of lowercase letters, numbers, and single hyphens.';
  }

  if ((form?.industry || '').trim().toLowerCase() === 'other') {
    const otherErr = validateIndustryOtherInput(form?.industry_other || '');
    if (otherErr) {
      errors.industry_other = otherErr;
    }
  }

  const tz = typeof form?.timezone === 'string' ? form.timezone.trim() : '';
  if (!tz) {
    errors.timezone = 'Primary workspace timezone is required.';
  }

  const schedule = typeof form?.working_schedule === 'string' ? form.working_schedule.trim() : '';
  if (!schedule) {
    errors.working_schedule = 'Default working schedule is required.';
  }

  const rawSupportEmail = typeof form?.support_email === 'string' ? form.support_email.trim() : '';
  if (rawSupportEmail) {
    const emailCheck = validateEmail(rawSupportEmail);
    if (!emailCheck.valid) {
      errors.support_email = emailCheck.error || 'Please enter a valid organization support email address.';
    }
  }

  return {
    errors,
    isValid: Object.keys(errors).length === 0,
  };
}

/**
 * Validate a selected organization logo file before upload.
 */
export function validateLogoFile(file) {
  if (!file) return 'Please select an image file.';
  if (!ALLOWED_LOGO_MIME_TYPES.includes(file.type)) {
    return 'Unsupported file type. Please upload a PNG, JPG, or WEBP image.';
  }
  if (file.size > MAX_LOGO_SIZE_BYTES) {
    return 'Logo image must be 2MB or smaller.';
  }
  return null;
}
