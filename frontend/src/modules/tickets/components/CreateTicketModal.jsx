import React, { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import ticketsService from '../../../services/ticketsService';
import projectsService from '../../../services/projectsService';
import { authService } from '../../../services/api';
import { taskService } from '../../tasks/services/taskService';
import { TASK_STATUS_LABEL } from '../../tasks/constants/taskEnums';
import Modal from '../../design-system/components/Modal';
import { isEffectiveProjectViewer } from '../../roles-permissions/constants/roleDefinitions';

const SLA_POLICY_ID_BY_SEVERITY = {
  blocker: 'sla_p0',
  critical: 'sla_p1',
  major: 'sla_p2',
  minor: 'sla_p3',
};

const toMinutes = (val, unit) => {
  const n = Number(val);
  if (!Number.isFinite(n) || n <= 0) return 0;
  const u = (unit || 'minutes').toLowerCase();
  if (u === 'hours') return n * 60;
  if (u === 'days') return n * 1440;
  return n;
};

const formatDurationLabel = (minutes) => {
  if (!minutes || minutes <= 0) return '';
  if (minutes % 1440 === 0) {
    const days = minutes / 1440;
    return `${days} ${days === 1 ? 'day' : 'days'}`;
  }
  if (minutes % 60 === 0) {
    const hrs = minutes / 60;
    return `${hrs} ${hrs === 1 ? 'hour' : 'hours'}`;
  }
  const hrs = Math.floor(minutes / 60);
  const mins = minutes % 60;
  return hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
};

const getTaskStatusBadgeClass = (status) => {
  const s = (status || '').toLowerCase();
  if (s === 'done' || s === 'resolved') return 'bg-status-resolved/10 text-status-resolved border-status-resolved/30';
  if (s === 'in_progress' || s === 'wip') return 'bg-status-wip/10 text-status-wip border-status-wip/30';
  if (s === 'in_review' || s === 'review') return 'bg-status-open/10 text-status-open border-status-open/30';
  return 'bg-canvas-lavender text-text-secondary border-border-subtle';
};

/**
 * CreateTicketModal
 * Aligned with project > task > ticket hierarchy:
 * - Required Project selector
 * - Optional Related Task selector: selecting a task auto-sets and locks Project;
 *   when opened from a task (defaultTaskId), both Project and Related Task are preselected and locked
 * - Project-scoped Assignee selector disabled until a project is chosen
 * - Reporter is set automatically by the server to the authenticated user
 * - Resolution target computed from severity and SLA policy as read-only text;
 *   authorized non-viewer members can optionally set a custom completion period during creation
 */
export const CreateTicketModal = ({
  isOpen,
  onClose,
  onTicketCreated,
  defaultProjectId = '',
  defaultTaskId = '',
}) => {
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [severity, setSeverity] = useState('');
  const [projectId, setProjectId] = useState(defaultProjectId || '');
  const [taskId, setTaskId] = useState(defaultTaskId || '');
  const [selectedTaskObj, setSelectedTaskObj] = useState(null);
  const [assigneeId, setAssigneeId] = useState('');
  const [deadlineOverride, setDeadlineOverride] = useState('');

  const [projects, setProjects] = useState([]);
  const [tasks, setTasks] = useState([]);
  const [isLoadingTasks, setIsLoadingTasks] = useState(false);
  const [taskSearch, setTaskSearch] = useState('');
  const [isTaskDropdownOpen, setIsTaskDropdownOpen] = useState(false);

  const [projectMembers, setProjectMembers] = useState([]);
  const [isLoadingMembers, setIsLoadingMembers] = useState(false);

  const [currentUser, setCurrentUser] = useState(() => authService.getCurrentUserSync());
  const [slaConfig, setSlaConfig] = useState(null);
  const [slaPolicies, setSlaPolicies] = useState([]);
  const [slaLoaded, setSlaLoaded] = useState(false);
  const [openedAtMs, setOpenedAtMs] = useState(() => Date.now());

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  const taskDropdownRef = useRef(null);
  const latestMembersProjRef = useRef('');
  const latestTasksReqRef = useRef(0);
  const submittingRef = useRef(false);
  const idempotencyEntryRef = useRef({ key: null, signature: '' });

  const isFromTask = Boolean(defaultTaskId);
  const isProjectLocked = isFromTask || Boolean(taskId);
  const isTaskLocked = isFromTask;

  const selectedProject = useMemo(
    () => projects.find((p) => p.id === projectId) || null,
    [projects, projectId]
  );
  const canSetCustomDeadline = Boolean(currentUser) && !isEffectiveProjectViewer(currentUser, selectedProject);

  const fetchProjectMembers = useCallback(async (targetProjId) => {
    if (!targetProjId) {
      latestMembersProjRef.current = '';
      setProjectMembers([]);
      setIsLoadingMembers(false);
      return;
    }

    latestMembersProjRef.current = targetProjId;
    setIsLoadingMembers(true);
    try {
      const data = await projectsService.getProjectMembers(targetProjId);
      if (latestMembersProjRef.current !== targetProjId) return;

      const rawMembers = Array.isArray(data) ? data : (data?.members || []);
      const uniqueMap = new Map();
      for (const m of rawMembers) {
        const u = m?.user || m;
        if (
          u &&
          u.id &&
          u.is_active !== false &&
          u.account_state !== 'inactive' &&
          u.status !== 'suspended' &&
          !uniqueMap.has(u.id)
        ) {
          uniqueMap.set(u.id, {
            ...u,
            project_role: m?.role || u.role,
          });
        }
      }
      const nextMembers = Array.from(uniqueMap.values());
      setProjectMembers(nextMembers);
      setAssigneeId((prev) => (prev && !nextMembers.some((m) => m.id === prev) ? '' : prev));
    } catch (err) {
      if (latestMembersProjRef.current !== targetProjId) return;
      console.error('Failed to load project members:', err);
      setProjectMembers([]);
    } finally {
      if (latestMembersProjRef.current === targetProjId) {
        setIsLoadingMembers(false);
      }
    }
  }, []);

  const fetchTasksForScope = useCallback(async (targetProjId) => {
    const reqId = ++latestTasksReqRef.current;
    setIsLoadingTasks(true);
    try {
      const params = targetProjId
        ? { project_id: targetProjId, page_size: 100 }
        : { page_size: 100 };
      const res = await taskService.list(params);
      if (latestTasksReqRef.current !== reqId) return;
      const items = res?.items || (Array.isArray(res) ? res : []);
      // Tickets require a project, so only tasks belonging to a project are selectable
      setTasks(items.filter((t) => Boolean(t?.project_id)));
    } catch (err) {
      if (latestTasksReqRef.current !== reqId) return;
      console.error('Failed to load tasks:', err);
      setTasks([]);
    } finally {
      if (latestTasksReqRef.current === reqId) {
        setIsLoadingTasks(false);
      }
    }
  }, []);

  // Reset form and load options when modal opens
  useEffect(() => {
    if (!isOpen) return;

    const initialProj = defaultProjectId || '';
    const initialTask = defaultTaskId || '';

    setTitle('');
    setDescription('');
    setSeverity('');
    setProjectId(initialProj);
    setTaskId(initialTask);
    setSelectedTaskObj(null);
    setAssigneeId('');
    setDeadlineOverride('');
    setTaskSearch('');
    setIsTaskDropdownOpen(false);
    setProjectMembers([]);
    setTasks([]);
    setError(null);
    setSubmitting(false);
    submittingRef.current = false;
    idempotencyEntryRef.current = { key: null, signature: '' };
    setOpenedAtMs(Date.now());

    const syncUser = authService.getCurrentUserSync();
    if (syncUser) {
      setCurrentUser(syncUser);
    } else {
      authService.getCurrentUser().then((u) => {
        if (u) setCurrentUser(u);
      });
    }

    const loadInitialData = async () => {
      try {
        const [projRes, slaCfgRes, slaPolRes] = await Promise.allSettled([
          projectsService.getProjects(),
          ticketsService.getSlaConfig(),
          ticketsService.getSlaPolicies(),
        ]);

        if (projRes.status === 'fulfilled') {
          const list = Array.isArray(projRes.value)
            ? projRes.value
            : (projRes.value?.projects || projRes.value?.items || []);
          setProjects(list || []);
        }
        if (slaCfgRes.status === 'fulfilled') {
          setSlaConfig(slaCfgRes.value || null);
        }
        if (slaPolRes.status === 'fulfilled') {
          setSlaPolicies(Array.isArray(slaPolRes.value) ? slaPolRes.value : []);
        }
      } catch (err) {
        console.error('Failed to load ticket modal options:', err);
      } finally {
        setSlaLoaded(true);
      }
    };

    loadInitialData();

    if (initialTask) {
      taskService.get(initialTask).then((t) => {
        if (t) {
          setSelectedTaskObj(t);
          if (t.project_id && t.project_id !== initialProj) {
            setProjectId(t.project_id);
            fetchProjectMembers(t.project_id);
          }
        }
      });
    }

    if (initialProj) {
      fetchProjectMembers(initialProj);
    }
    fetchTasksForScope(initialProj);
  }, [isOpen, defaultProjectId, defaultTaskId, fetchProjectMembers, fetchTasksForScope]);

  // Close task dropdown on outside click or Escape
  useEffect(() => {
    const handleOutside = (e) => {
      if (taskDropdownRef.current && !taskDropdownRef.current.contains(e.target)) {
        setIsTaskDropdownOpen(false);
      }
    };
    const handleKey = (e) => {
      if (e.key === 'Escape') setIsTaskDropdownOpen(false);
    };
    if (isTaskDropdownOpen) {
      document.addEventListener('mousedown', handleOutside);
      document.addEventListener('keydown', handleKey);
    }
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleKey);
    };
  }, [isTaskDropdownOpen]);

  const handleProjectChange = (newProjId) => {
    if (isProjectLocked) return;
    setProjectId(newProjId);
    setAssigneeId('');
    fetchProjectMembers(newProjId);
    fetchTasksForScope(newProjId);
  };

  const handleSelectTask = (task) => {
    if (isTaskLocked) return;
    if (!task) {
      setTaskId('');
      setSelectedTaskObj(null);
      setIsTaskDropdownOpen(false);
      setTaskSearch('');
      return;
    }

    setTaskId(task.id);
    setSelectedTaskObj(task);
    setIsTaskDropdownOpen(false);
    setTaskSearch('');

    if (task.project_id && task.project_id !== projectId) {
      setProjectId(task.project_id);
      fetchProjectMembers(task.project_id);
      fetchTasksForScope(task.project_id);
    }
  };

  const resolvedSelectedTask = useMemo(() => {
    if (!taskId) return null;
    if (selectedTaskObj && selectedTaskObj.id === taskId) return selectedTaskObj;
    return tasks.find((t) => t.id === taskId) || null;
  }, [taskId, selectedTaskObj, tasks]);

  const filteredTasks = useMemo(() => {
    const scoped = projectId ? tasks.filter((t) => t.project_id === projectId) : tasks;
    const q = taskSearch.trim().toLowerCase();
    if (!q) return scoped;
    return scoped.filter((t) => {
      const key = (t.task_number || t.key || '').toLowerCase();
      const tTitle = (t.title || '').toLowerCase();
      return key.includes(q) || tTitle.includes(q);
    });
  }, [tasks, projectId, taskSearch]);

  // Compute SLA resolution target from selected severity and SLA policy
  const computedSlaTarget = useMemo(() => {
    if (!severity) return null;
    const sev = severity.toLowerCase();
    let minutes = 0;
    let sourceLabel = 'SLA Policy';

    const cfgTarget = slaConfig?.configured ? slaConfig?.targets?.[sev] : null;
    if (cfgTarget && cfgTarget.resolution_value) {
      minutes = toMinutes(cfgTarget.resolution_value, cfgTarget.resolution_unit);
      sourceLabel = 'Workspace SLA Policy';
    } else if (slaPolicies.length > 0) {
      const policyId = SLA_POLICY_ID_BY_SEVERITY[sev];
      const match = slaPolicies.find((p) => p.id === policyId);
      if (match?.resolution_time_minutes) {
        minutes = Number(match.resolution_time_minutes);
        sourceLabel = match.name || 'Default SLA Policy';
      }
    }

    if (!minutes) return null;
    const targetDate = new Date(openedAtMs + minutes * 60 * 1000);
    return {
      minutes,
      durationLabel: formatDurationLabel(minutes),
      sourceLabel,
      formattedDate: targetDate.toLocaleString(undefined, {
        month: 'short',
        day: 'numeric',
        year: 'numeric',
        hour: 'numeric',
        minute: '2-digit',
      }),
    };
  }, [severity, slaConfig, slaPolicies, openedAtMs]);

  const hasUnsavedChanges = Boolean(
    title.trim() ||
    description.trim() ||
    severity ||
    (!isFromTask && projectId && projectId !== (defaultProjectId || '')) ||
    (!isFromTask && taskId) ||
    assigneeId ||
    deadlineOverride
  );

  const handleSubmit = async (e) => {
    if (e && e.preventDefault) e.preventDefault();
    if (submittingRef.current || submitting) return;
    if (!title.trim() || !projectId || !severity) {
      setError('Title, Project, and Severity are required.');
      return;
    }

    let parsedCustomDeadlineIso;
    if (canSetCustomDeadline && deadlineOverride) {
      const parsedDeadline = new Date(deadlineOverride);
      if (Number.isNaN(parsedDeadline.getTime()) || parsedDeadline.getTime() <= Date.now()) {
        setError('Custom completion period must be a valid future date and time.');
        return;
      }
      parsedCustomDeadlineIso = parsedDeadline.toISOString();
    }

    const effectiveTaskId = taskId || defaultTaskId || undefined;
    const payload = {
      title: title.trim(),
      description: description.trim() || undefined,
      severity: severity.toLowerCase(),
      project_id: projectId,
      task_id: effectiveTaskId,
      assignee_id: assigneeId || undefined,
      ...(parsedCustomDeadlineIso ? { deadline: parsedCustomDeadlineIso } : {}),
    };
    const payloadSig = JSON.stringify(payload);
    if (!idempotencyEntryRef.current.key || idempotencyEntryRef.current.signature !== payloadSig) {
      const nextKey =
        typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
          ? crypto.randomUUID()
          : `tkt_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      idempotencyEntryRef.current = { key: nextKey, signature: payloadSig };
    }

    submittingRef.current = true;
    setSubmitting(true);
    setError(null);

    try {
      const newTicket = await ticketsService.createTicket(payload, {
        headers: { 'X-Idempotency-Key': idempotencyEntryRef.current.key },
      });
      idempotencyEntryRef.current = { key: null, signature: '' };
      onTicketCreated?.(newTicket);
      onClose();
    } catch (err) {
      console.error('Failed to create ticket:', err);
      const isTimeout = err?.errorCode === 'timeout' || err?.code === 'ECONNABORTED';
      if (isTimeout) {
        setError(
          'Ticket submission timed out waiting for server confirmation. Click Create Ticket again to safely check or retry without creating duplicates.'
        );
      } else {
        const detail = err.response?.data?.detail;
        const msg = Array.isArray(detail)
          ? detail.map((d) => d?.msg || String(d)).join(', ')
          : typeof detail === 'string'
          ? detail
          : detail?.message || err.message || 'Failed to file ticket. Please verify inputs.';
        setError(msg);
      }
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  const handleRequestClose = () => {
    if (submittingRef.current || submitting) return;
    onClose();
  };

  const footer = (
    <div className="flex items-center justify-end gap-space-sm w-full">
      <button
        type="button"
        onClick={handleRequestClose}
        disabled={submitting}
        className="px-4 py-2.5 rounded-xl border border-border-subtle text-text-secondary hover:bg-canvas-lavender font-label-md text-label-md transition-colors disabled:opacity-50"
      >
        Cancel
      </button>
      <button
        type="button"
        onClick={handleSubmit}
        disabled={submitting}
        className="px-5 py-2.5 rounded-xl bg-btn-primary hover:bg-primary-hover text-on-primary font-label-md text-label-md shadow-sm transition-all flex items-center gap-1.5 disabled:opacity-50"
      >
        {submitting ? (
          <>
            <span className="material-symbols-outlined text-[16px] animate-spin">refresh</span>
            <span>Submitting...</span>
          </>
        ) : (
          <>
            <span className="material-symbols-outlined text-[16px]">add</span>
            <span>Create Ticket</span>
          </>
        )}
      </button>
    </div>
  );

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleRequestClose}
      title="Create Ticket"
      subtitle="File a new operational incident, bug, or request with automatic SLA assignment."
      size="lg"
      footer={footer}
      hasUnsavedChanges={hasUnsavedChanges}
    >
      <form onSubmit={handleSubmit} className="flex flex-col gap-space-md">
        {error && (
          <div role="alert" className="p-3 rounded-lg bg-error-container text-on-error-container font-body-sm text-body-sm flex items-center gap-2">
            <span className="material-symbols-outlined text-lg">error</span>
            <span>{error}</span>
          </div>
        )}

        {/* Title */}
        <div>
          <label htmlFor="create-ticket-title" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block mb-1">
            Ticket Title <span className="text-error">*</span>
          </label>
          <input
            id="create-ticket-title"
            type="text"
            className="w-full h-11 px-3.5 rounded-xl border border-border-subtle bg-canvas-main text-text-primary font-body-sm placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-primary/20 focus:border-primary"
            placeholder="e.g. Intermittent timeout when saving user profile"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            aria-required="true"
            required
            autoFocus
          />
        </div>

        {/* Project & Severity Row */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-space-md">
          {/* Project */}
          <div>
            <div className="flex items-center justify-between mb-1">
              <label htmlFor="create-ticket-project" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block">
                Project <span className="text-error">*</span>
              </label>
              {isProjectLocked && (
                <span className="text-[11px] text-text-muted flex items-center gap-0.5">
                  <span className="material-symbols-outlined text-[13px]">lock</span>
                  Locked to task
                </span>
              )}
            </div>
            <select
              id="create-ticket-project"
              disabled={isProjectLocked}
              aria-required="true"
              className={`w-full h-10 px-3 rounded-lg border border-border-subtle text-text-primary font-body-sm focus:outline-none focus:ring-2 focus:ring-primary/20 ${
                isProjectLocked
                  ? 'bg-canvas-main/60 text-text-secondary cursor-not-allowed opacity-80'
                  : 'bg-canvas-main'
              }`}
              value={projectId}
              onChange={(e) => handleProjectChange(e.target.value)}
              required
            >
              <option value="">Select project</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name} ({p.key})
                </option>
              ))}
            </select>
          </div>

          {/* Severity */}
          <div>
            <label htmlFor="create-ticket-severity" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block mb-1">
              Severity Level <span className="text-error">*</span>
            </label>
            <select
              id="create-ticket-severity"
              className="w-full h-10 px-3 rounded-lg border border-border-subtle bg-canvas-main text-text-primary font-body-sm focus:outline-none focus:ring-2 focus:ring-primary/20"
              value={severity}
              onChange={(e) => setSeverity(e.target.value)}
              aria-required="true"
              required
            >
              <option value="">Select severity</option>
              <option value="blocker">Blocker (Immediate P0)</option>
              <option value="critical">Critical (P1)</option>
              <option value="major">Major (P2)</option>
              <option value="minor">Minor (P3)</option>
            </select>
          </div>
        </div>

        {/* Related Task (Optional) */}
        <div className="relative" ref={taskDropdownRef}>
          <div className="flex items-center justify-between mb-1">
            <label htmlFor="create-ticket-task-btn" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block">
              Related Task (Optional)
            </label>
            {isTaskLocked && (
              <span className="text-[11px] text-text-muted flex items-center gap-0.5">
                <span className="material-symbols-outlined text-[13px]">lock</span>
                Locked
              </span>
            )}
          </div>

          <button
            id="create-ticket-task-btn"
            type="button"
            disabled={isTaskLocked}
            aria-haspopup="listbox"
            aria-expanded={isTaskDropdownOpen}
            onClick={() => {
              if (!isTaskLocked) setIsTaskDropdownOpen((prev) => !prev);
            }}
            className={`w-full min-h-[40px] px-3 py-2 rounded-lg border text-left flex items-center justify-between gap-2 text-body-sm transition-all ${
              isTaskLocked
                ? 'bg-canvas-main/60 border-border-subtle text-text-secondary cursor-not-allowed opacity-80'
                : isTaskDropdownOpen
                ? 'bg-surface-card border-primary ring-2 ring-primary/20 text-text-primary'
                : 'bg-canvas-main hover:bg-surface-card border-border-subtle text-text-primary shadow-xs'
            }`}
          >
            <div className="flex items-center gap-2 min-w-0 flex-1">
              <span className="material-symbols-outlined text-[18px] text-text-muted shrink-0">
                {resolvedSelectedTask ? 'task_alt' : 'assignment'}
              </span>
              {resolvedSelectedTask ? (
                <div className="flex items-center gap-2 min-w-0 flex-1 truncate">
                  <span className="font-mono font-bold text-xs text-primary bg-primary-fixed/40 px-1.5 py-0.5 rounded shrink-0">
                    {resolvedSelectedTask.task_number || resolvedSelectedTask.key}
                  </span>
                  <span className="font-medium truncate text-text-primary">
                    {resolvedSelectedTask.title}
                  </span>
                  {resolvedSelectedTask.status && (
                    <span className={`px-1.5 py-0.2 rounded text-[10px] font-semibold border shrink-0 ${getTaskStatusBadgeClass(resolvedSelectedTask.status)}`}>
                      {TASK_STATUS_LABEL[resolvedSelectedTask.status] || resolvedSelectedTask.status}
                    </span>
                  )}
                </div>
              ) : (
                <span className="text-text-muted">
                  {taskId ? 'Loading task...' : 'No related task'}
                </span>
              )}
            </div>

            <div className="flex items-center gap-1 shrink-0">
              {resolvedSelectedTask && !isTaskLocked && (
                <span
                  role="button"
                  tabIndex={0}
                  onClick={(e) => {
                    e.stopPropagation();
                    handleSelectTask(null);
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      e.stopPropagation();
                      handleSelectTask(null);
                    }
                  }}
                  aria-label="Clear related task"
                  title="Clear related task"
                  className="w-5 h-5 rounded-full hover:bg-canvas-lavender flex items-center justify-center text-text-muted hover:text-text-primary transition-colors"
                >
                  <span className="material-symbols-outlined text-[14px]">close</span>
                </span>
              )}
              <span className="material-symbols-outlined text-[18px] text-text-muted">
                {isTaskLocked ? 'lock' : isTaskDropdownOpen ? 'expand_less' : 'expand_more'}
              </span>
            </div>
          </button>

          {isTaskDropdownOpen && !isTaskLocked && (
            <div
              role="listbox"
              aria-label="Project tasks"
              className="absolute left-0 right-0 top-full mt-1.5 z-50 bg-surface-card rounded-xl shadow-xl border border-border-subtle overflow-hidden flex flex-col max-h-72 animate-in fade-in zoom-in-95 duration-150"
            >
              <div className="p-2 border-b border-border-subtle bg-canvas-main/40">
                <div className="relative flex items-center">
                  <span className="material-symbols-outlined absolute left-2.5 text-text-muted text-[16px]">
                    search
                  </span>
                  <input
                    type="text"
                    autoFocus
                    value={taskSearch}
                    onChange={(e) => setTaskSearch(e.target.value)}
                    placeholder="Search tasks by key or title..."
                    aria-label="Search tasks"
                    className="w-full h-8 pl-8 pr-3 rounded-md bg-canvas-main border border-border-subtle text-xs text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-1 focus:ring-primary focus:border-primary"
                  />
                </div>
              </div>

              <div className="flex-1 overflow-y-auto p-1 divide-y divide-border-subtle/30">
                <button
                  type="button"
                  role="option"
                  aria-selected={!taskId}
                  onClick={() => handleSelectTask(null)}
                  className={`w-full px-3 py-2 text-left rounded-lg text-xs flex items-center justify-between gap-2 transition-colors ${
                    !taskId
                      ? 'bg-primary-fixed/30 text-primary font-semibold'
                      : 'hover:bg-canvas-lavender text-text-secondary'
                  }`}
                >
                  <div className="flex items-center gap-2">
                    <span className="material-symbols-outlined text-[16px] text-text-muted">block</span>
                    <span>No related task</span>
                  </div>
                  {!taskId && (
                    <span className="material-symbols-outlined text-[16px] text-primary">check</span>
                  )}
                </button>

                {isLoadingTasks ? (
                  <div className="py-6 flex items-center justify-center gap-2 text-text-muted text-xs">
                    <span className="material-symbols-outlined text-sm animate-spin">refresh</span>
                    <span>Loading tasks...</span>
                  </div>
                ) : filteredTasks.length === 0 ? (
                  <div className="py-6 text-center text-text-muted text-xs">
                    {projectId
                      ? 'No tasks found in this project.'
                      : 'No project tasks found.'}
                  </div>
                ) : (
                  filteredTasks.map((t) => {
                    const isSelected = t.id === taskId;
                    const statusLabel = TASK_STATUS_LABEL[t.status] || t.status;
                    return (
                      <button
                        key={t.id}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        onClick={() => handleSelectTask(t)}
                        className={`w-full px-3 py-2 text-left rounded-lg text-xs flex items-center justify-between gap-2 transition-colors ${
                          isSelected
                            ? 'bg-primary-fixed/30 text-primary font-semibold'
                            : 'hover:bg-canvas-lavender text-text-primary'
                        }`}
                      >
                        <div className="flex items-center gap-2 min-w-0 flex-1">
                          <span className="font-mono font-bold text-[11px] text-primary shrink-0">
                            {t.task_number || t.key}
                          </span>
                          <span className="truncate">{t.title}</span>
                        </div>
                        <div className="flex items-center gap-2 shrink-0">
                          <span className={`px-1.5 py-0.2 rounded text-[10px] font-semibold border ${getTaskStatusBadgeClass(t.status)}`}>
                            {statusLabel}
                          </span>
                          {isSelected && (
                            <span className="material-symbols-outlined text-[16px] text-primary">check</span>
                          )}
                        </div>
                      </button>
                    );
                  })
                )}
              </div>
            </div>
          )}
        </div>

        {/* Assignee */}
        <div>
          <div className="flex items-center justify-between mb-1">
            <label htmlFor="create-ticket-assignee" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block">
              Assignee
            </label>
            {isLoadingMembers && (
              <span className="text-[11px] text-text-muted flex items-center gap-1">
                <span className="material-symbols-outlined text-[13px] animate-spin">refresh</span>
                Loading...
              </span>
            )}
          </div>
          <select
            id="create-ticket-assignee"
            disabled={!projectId || isLoadingMembers}
            className={`w-full h-10 px-3 rounded-lg border border-border-subtle text-text-primary font-body-sm focus:outline-none focus:ring-2 focus:ring-primary/20 ${
              !projectId
                ? 'bg-canvas-main/50 text-text-muted cursor-not-allowed opacity-65'
                : 'bg-canvas-main'
            }`}
            value={assigneeId}
            onChange={(e) => setAssigneeId(e.target.value)}
          >
            <option value="">{projectId ? 'Unassigned' : 'Select a project first'}</option>
            {projectMembers.map((u) => (
              <option key={u.id} value={u.id}>
                {u.display_name || u.full_name || u.email} ({u.project_role || u.role || 'member'})
              </option>
            ))}
          </select>
        </div>

        {/* Resolution Target (SLA Policy) */}
        <div className="space-y-2">
          <div>
            <span id="create-ticket-sla-label" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block mb-1">
              Resolution Target (SLA Policy)
            </span>
            <div
              role="status"
              aria-labelledby="create-ticket-sla-label"
              className="w-full px-3.5 py-2.5 rounded-lg border border-border-subtle bg-canvas-main/70 text-text-primary font-body-sm flex items-center justify-between gap-2"
            >
              <div className="flex items-center gap-2 min-w-0">
                <span className="material-symbols-outlined text-[18px] text-primary shrink-0">schedule</span>
                {!severity ? (
                  <span className="text-text-muted">
                    Select a severity level to compute the SLA resolution target.
                  </span>
                ) : computedSlaTarget ? (
                  <span className="truncate">
                    <strong>{computedSlaTarget.durationLabel}</strong> ({computedSlaTarget.sourceLabel}) — Target: {computedSlaTarget.formattedDate}
                  </span>
                ) : !slaLoaded ? (
                  <span className="text-text-muted">Loading SLA policy...</span>
                ) : (
                  <span className="text-text-muted">
                    Resolution target will be computed by the server from the SLA policy.
                  </span>
                )}
              </div>
            </div>
          </div>

          {canSetCustomDeadline && (
            <div>
              <label htmlFor="create-ticket-deadline-override" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block mb-1">
                Custom Completion Period (Optional)
              </label>
              <input
                id="create-ticket-deadline-override"
                type="datetime-local"
                className="w-full h-10 px-3 rounded-lg border border-border-subtle bg-canvas-main text-text-primary font-body-sm focus:outline-none focus:ring-2 focus:ring-primary/20"
                value={deadlineOverride}
                onChange={(e) => setDeadlineOverride(e.target.value)}
              />
              <p className="text-[11px] text-text-muted mt-1">
                Leave empty to use the SLA policy resolution target above.
              </p>
            </div>
          )}
        </div>

        {/* Description */}
        <div>
          <label htmlFor="create-ticket-description" className="font-label-sm text-label-sm text-text-muted uppercase tracking-wider block mb-1">
            Description
          </label>
          <textarea
            id="create-ticket-description"
            className="w-full p-3 rounded-xl border border-border-subtle bg-canvas-main text-text-primary font-body-sm placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-primary/20 resize-none"
            rows={3}
            placeholder="Detailed description of symptoms, logs, or reproduction steps..."
            value={description}
            onChange={(e) => setDescription(e.target.value)}
          />
        </div>
      </form>
    </Modal>
  );
};

export default CreateTicketModal;
