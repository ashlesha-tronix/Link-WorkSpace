/**
 * Canonical Organization Role Definitions
 * Aligned with backend organization role families:
 * owner, admin, manager, lead, member, viewer.
 * Preserves display compatibility for legacy persisted roles (project_manager, employee, developer).
 */

export const CANONICAL_ORG_ROLES = [
  {
    id: 'owner',
    label: 'Organization Owner',
    shortLabel: 'Owner',
    tier: 'Tier 1',
    hierarchyRank: 100,
    badgeClass: 'bg-[#6040F0] text-white',
    description:
      'Full control over workspace settings, SLA policies, member administration, Owner role assignments, projects, RCA approvals, and ticket governance.',
    highlights: [
      'Manage workspace identity, branding, and SLA policies',
      'Assign any organization role, including Organization Owner',
      'Verify, close, reopen, and reassign any organization ticket',
    ],
  },
  {
    id: 'admin',
    label: 'Administrator',
    shortLabel: 'Admin',
    tier: 'Tier 1',
    hierarchyRank: 80,
    badgeClass: 'bg-[#eeecff] dark:bg-[#2e2f41] text-[#6040F0] dark:text-[#cabeff]',
    description:
      'Manages workspace settings, SLA policies, notifications, team invitations, join requests, non-Owner role assignments, and audit logs. Restricted projects require explicit membership or Project Lead assignment.',
    highlights: [
      'Configure workspace settings, notifications, and SLA rules',
      'Invite members, review join requests, and assign non-Owner roles',
      'Manage open projects, formal RCAs, and organization audit logs (restricted projects require assignment)',
    ],
  },
  {
    id: 'manager',
    label: 'Manager',
    shortLabel: 'Manager',
    tier: 'Tier 2',
    hierarchyRank: 60,
    badgeClass: 'bg-[#3888F8]/10 text-[#3888F8]',
    description:
      'Creates and archives projects, delegates tasks, pins discussions, approves formal RCAs, verifies and closes eligible tickets, and manages tickets they originally created.',
    highlights: [
      'Create and archive workspace projects',
      'Verify and close eligible tickets within authorized projects',
      'Reopen and reassign tickets they originally created',
    ],
  },
  {
    id: 'lead',
    label: 'Team Lead',
    shortLabel: 'Team Lead',
    tier: 'Tier 2',
    hierarchyRank: 60,
    badgeClass: 'bg-[#28C078]/10 text-[#28C078]',
    description:
      'Creates and archives projects, delegates tasks, pins discussions, approves formal RCAs, verifies and closes eligible tickets, and manages tickets they originally created.',
    highlights: [
      'Approve formal Root Cause Analysis (RCA) reports',
      'Verify and close eligible tickets within authorized projects',
      'Reopen and reassign tickets they originally created',
    ],
  },
  {
    id: 'member',
    label: 'Member',
    shortLabel: 'Member',
    tier: 'Tier 3',
    hierarchyRank: 40,
    badgeClass: 'bg-[#F5F4FC] dark:bg-[#242542] text-[#5C5C70] dark:text-[#cabeff]',
    description:
      'Standard workspace contributor. Collaborates across organization-visible and assigned restricted projects, creates tasks and tickets, and handles assigned ticket workflows.',
    highlights: [
      'Create and update tasks they own or are assigned to',
      'Report tickets and execute assigned ticket workflow actions',
      'Participate in discussions, upload files, and draft RCAs',
    ],
  },
  {
    id: 'viewer',
    label: 'Viewer',
    shortLabel: 'Viewer',
    tier: 'Tier 4',
    hierarchyRank: 20,
    badgeClass: 'bg-[#9C9CA9]/15 text-[#5C5C70] dark:text-[#a0a0b8]',
    description:
      'Read-only lowest tier in the organization role hierarchy. Views authorized projects, tasks, tickets, discussions, and reports. Write actions require an explicit contributor or leadership role on a specific project.',
    highlights: [
      'View organization-visible and assigned restricted projects',
      'Read tasks, tickets, discussions, SLA overviews, and download authorized files',
      'Read-only by default unless granted an explicit contributor or lead role in a project',
    ],
  },
];

const ORG_ROLE_ALIASES = {
  project_manager: 'manager',
  'project-manager': 'manager',
  employee: 'member',
  developer: 'member',
};

const CONTRIBUTOR_PROJECT_ROLES = new Set([
  'owner',
  'lead',
  'admin',
  'manager',
  'project_manager',
  'maintainer',
  'developer',
  'member',
  'qa',
]);

export function normalizeOrgRole(role) {
  const clean = String(role || 'member').trim().toLowerCase();
  return ORG_ROLE_ALIASES[clean] || clean || 'member';
}

export function getEffectiveOrgRole(currentUser, targetOrgId = null) {
  if (!currentUser || typeof currentUser !== 'object') return 'member';
  const orgId = targetOrgId || currentUser.organization_id;
  if (Array.isArray(currentUser.memberships) && orgId) {
    const orgMemberships = currentUser.memberships.filter(
      (m) => m && (m.organization_id === orgId || m.id === orgId)
    );
    if (orgMemberships.length > 0) {
      const active = orgMemberships.find(
        (m) => !m.status || String(m.status).toLowerCase() === 'active'
      );
      return normalizeOrgRole(active?.role || 'viewer');
    }
  }
  return normalizeOrgRole(currentUser.role || 'member');
}

export function isProjectAccessibleToUser(currentUser, project) {
  if (!currentUser) return false;
  if (!project) return true;
  const orgRole = getEffectiveOrgRole(currentUser, project.organization_id || project.organization?.id);
  if (orgRole === 'owner') return true;
  const normalizedVisibility = String(project.visibility || 'organization').trim().toLowerCase();
  const isRestricted = normalizedVisibility === 'restricted' || normalizedVisibility === 'private';
  if (!isRestricted) return true;
  const userId = currentUser.id || currentUser.sub;
  if (!userId) return false;
  if (project.lead_id && project.lead_id === userId) return true;
  return Array.isArray(project.members) && project.members.some((m) => (m?.user_id || m?.id) === userId);
}

export function isEffectiveProjectViewer(currentUser, project = null) {
  if (!currentUser) return true;
  const orgRole = getEffectiveOrgRole(currentUser, project?.organization_id || project?.organization?.id);
  if (orgRole === 'owner') return false;
  const userId = currentUser.id || currentUser.sub;
  if (project && userId) {
    if (project.lead_id && project.lead_id === userId) return false;
    if (Array.isArray(project.members)) {
      const pm = project.members.find((m) => (m?.user_id || m?.id) === userId);
      const pmRole = String(pm?.role || '').trim().toLowerCase();
      if (pmRole === 'viewer') return true;
      if (orgRole === 'viewer') return !CONTRIBUTOR_PROJECT_ROLES.has(pmRole);
    }
  }
  return orgRole === 'viewer';
}

export function canWriteInProject(currentUser, project = null) {
  if (!currentUser) return false;
  if (project && !isProjectAccessibleToUser(currentUser, project)) return false;
  return !isEffectiveProjectViewer(currentUser, project);
}

export function canDeleteProjectFile(currentUser, file, project = null) {
  if (!currentUser || !file) return false;
  const resolvedProject = project || file.project || null;
  if (resolvedProject && !isProjectAccessibleToUser(currentUser, resolvedProject)) {
    return false;
  }
  const orgRole = getEffectiveOrgRole(currentUser, resolvedProject?.organization_id);
  const userId = currentUser.id || currentUser.sub;
  if (orgRole === 'owner') return true;
  if (resolvedProject?.lead_id && userId && resolvedProject.lead_id === userId) return true;
  if (isEffectiveProjectViewer(currentUser, resolvedProject)) return false;
  if (orgRole === 'admin') return true;
  const uploaderId = file.uploader_id || file.uploaded_by || file.uploader?.id;
  return Boolean(uploaderId && userId && uploaderId === userId);
}

export function canAccessOrgAuditLogs(currentUser) {
  if (!currentUser) return false;
  const orgRole = getEffectiveOrgRole(currentUser);
  return orgRole === 'owner' || orgRole === 'admin';
}

const LEGACY_ROLE_META = {
  project_manager: {
    id: 'project_manager',
    label: 'Project Manager (Legacy)',
    shortLabel: 'Project Manager',
    canonicalFamily: 'manager',
    tier: 'Legacy',
    badgeClass: 'bg-[#F8A040]/15 text-[#B86A00] dark:text-[#F8A040]',
    description:
      'Legacy role normalized to Manager at runtime (project creation/archival, RCA approvals, ticket verification, and creator-scoped ticket governance).',
    highlights: [
      'Normalized to Manager permissions across projects, RCAs, discussions, and tickets',
    ],
  },
  employee: {
    id: 'employee',
    label: 'Employee (Legacy)',
    shortLabel: 'Employee',
    canonicalFamily: 'member',
    tier: 'Legacy',
    badgeClass: 'bg-[#F5F4FC] dark:bg-[#242542] text-[#5C5C70] dark:text-[#cabeff]',
    description: 'Legacy role identifier with standard Member permissions.',
    highlights: CANONICAL_ORG_ROLES.find((r) => r.id === 'member').highlights,
  },
  developer: {
    id: 'developer',
    label: 'Developer (Legacy)',
    shortLabel: 'Developer',
    canonicalFamily: 'member',
    tier: 'Legacy',
    badgeClass: 'bg-[#F5F4FC] dark:bg-[#242542] text-[#5C5C70] dark:text-[#cabeff]',
    description: 'Legacy role identifier with standard Member-level collaboration access.',
    highlights: CANONICAL_ORG_ROLES.find((r) => r.id === 'member').highlights,
  },
};

export function getOrgRoleMeta(roleId, backendRoleDefs = null) {
  const clean = String(roleId || 'member').trim().toLowerCase();
  const canonical = CANONICAL_ORG_ROLES.find((r) => r.id === clean);
  if (canonical) {
    const backendMatch = Array.isArray(backendRoleDefs)
      ? backendRoleDefs.find((b) => b.id === clean)
      : null;
    return backendMatch
      ? {
          ...canonical,
          label: backendMatch.label || canonical.label,
          description: backendMatch.description || canonical.description,
          highlights: backendMatch.highlights || canonical.highlights,
          tier: backendMatch.tier || canonical.tier,
          hierarchyRank: backendMatch.hierarchy_rank ?? canonical.hierarchyRank,
        }
      : canonical;
  }
  if (LEGACY_ROLE_META[clean]) {
    return LEGACY_ROLE_META[clean];
  }
  return {
    id: clean,
    label: clean
      .split('_')
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(' '),
    shortLabel: clean,
    tier: 'Custom',
    badgeClass: 'bg-[#F5F4FC] dark:bg-[#242542] text-[#5C5C70] dark:text-[#cabeff]',
    description: 'Organization role.',
    highlights: [],
  };
}

/**
 * Determine whether the caller can open/submit role changes for targetMember.
 */
export function canEditMemberRole(callerUser, targetMember) {
  if (!callerUser || !targetMember) return false;
  const callerRole = normalizeOrgRole(callerUser.role);
  if (callerRole !== 'owner' && callerRole !== 'admin') {
    return false;
  }
  const targetRole = normalizeOrgRole(targetMember.role);
  if (callerRole === 'admin') {
    // Admin cannot change their own role or modify an Owner
    if (callerUser.id && targetMember.id && callerUser.id === targetMember.id) {
      return false;
    }
    if (targetRole === 'owner') {
      return false;
    }
  }
  return true;
}

/**
 * Return the list of canonical organization roles the caller is authorized to assign.
 * Respects backend rbacData.assignable_roles when available.
 */
export function getAssignableOrgRoles(callerRole, backendAssignableRoles = null) {
  const cleanCaller = normalizeOrgRole(callerRole);
  if (cleanCaller !== 'owner' && cleanCaller !== 'admin') {
    return [];
  }

  if (Array.isArray(backendAssignableRoles) && backendAssignableRoles.length > 0) {
    return backendAssignableRoles.map((r) => getOrgRoleMeta(r.id, backendAssignableRoles));
  }

  const allowedIds =
    cleanCaller === 'owner'
      ? ['owner', 'admin', 'manager', 'lead', 'member', 'viewer']
      : ['admin', 'manager', 'lead', 'member', 'viewer'];

  return allowedIds.map((id) => getOrgRoleMeta(id));
}

/**
 * Return the canonical organization roles offered in the Invite Member modal.
 * Only Owner or Admin can invite; neither invites Owners via the invite modal.
 */
export function getInvitableOrgRoles(callerRole) {
  const cleanCaller = normalizeOrgRole(callerRole);
  if (cleanCaller !== 'owner' && cleanCaller !== 'admin') {
    return [];
  }
  return ['admin', 'manager', 'lead', 'member', 'viewer'].map((id) => getOrgRoleMeta(id));
}

/**
 * Match a member's persisted role against a canonical role filter option.
 */
export function matchesRoleFilter(memberRole, filterRole) {
  if (!filterRole || filterRole === 'all') return true;
  const cleanMember = normalizeOrgRole(memberRole);
  const cleanFilter = normalizeOrgRole(filterRole);
  return cleanMember === cleanFilter;
}
