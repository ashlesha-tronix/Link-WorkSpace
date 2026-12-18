import React, { useState, useEffect, useCallback, useRef } from 'react';
import { useParams, Outlet, useNavigate } from 'react-router-dom';
import ProjectHeaderTabs from './ProjectHeaderTabs';
import projectsService from '../../services/projectsService';
import { connectTasksWebSocket } from '../tasks/services/taskService';
import { safeCloseWebSocket } from '../../services/api';

/**
 * ProjectWorkspacePage
 * Root page component managing project context across all tab routes:
 * /workspace/projects/:id (defaults to /overview)
 * /workspace/projects/:id/overview
 * /workspace/projects/:id/board
 * /workspace/projects/:id/timeline
 * /workspace/projects/:id/discussions
 * /workspace/projects/:id/files
 * /workspace/projects/:id/activity
 */
export const ProjectWorkspacePage = () => {
  const { id } = useParams();
  const navigate = useNavigate();

  const [project, setProject] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [taskSyncVersion, setTaskSyncVersion] = useState(0);

  const projectRef = useRef(null);
  const syncTimerRef = useRef(null);

  const fetchProject = useCallback(async ({ silent = false } = {}) => {
    try {
      if (!silent) setLoading(true);
      setError(null);
      const data = await projectsService.getProject(id);
      projectRef.current = data;
      setProject(data);
    } catch (err) {
      console.error('Failed to load project workspace:', err);
      const status = err?.response?.status || err?.status;
      if (!silent || status === 404 || status === 403) {
        if (status === 404 || status === 403) {
          projectRef.current = null;
          setProject(null);
        }
        setError(err?.response?.data?.detail || err.message || 'Project not found');
      }
    } finally {
      if (!silent) setLoading(false);
    }
  }, [id]);

  const handleProjectUpdated = useCallback(() => {
    fetchProject({ silent: true });
  }, [fetchProject]);

  const scheduleProjectSync = useCallback(() => {
    if (syncTimerRef.current) {
      clearTimeout(syncTimerRef.current);
    }
    syncTimerRef.current = setTimeout(() => {
      syncTimerRef.current = null;
      fetchProject({ silent: true });
      setTaskSyncVersion((v) => v + 1);
    }, 80);
  }, [fetchProject]);

  useEffect(() => {
    fetchProject();
  }, [fetchProject]);

  useEffect(() => {
    const matchesCurrentProject = (taskObj) => {
      const currentProj = projectRef.current;
      const targetProjId = taskObj?.project_id;
      if (!targetProjId) return false;
      return targetProjId === id || (currentProj?.id && targetProjId === currentProj.id);
    };

    const handleLocalTaskEvent = (e) => {
      const detail = e?.detail;
      // If project_id is unknown (e.g. delete event) or matches this project, refresh
      if (!detail || !detail.project_id || matchesCurrentProject(detail)) {
        scheduleProjectSync();
      }
    };

    window.addEventListener('task-created', handleLocalTaskEvent);
    window.addEventListener('task-updated', handleLocalTaskEvent);
    window.addEventListener('task-deleted', handleLocalTaskEvent);
    window.addEventListener('ticket-created', scheduleProjectSync);
    window.addEventListener('project-membership-updated', scheduleProjectSync);

    const ws = connectTasksWebSocket((payload) => {
      if (!payload?.event) return;
      if (payload.event === 'task_created' || payload.event === 'task_updated') {
        if (!payload.task || !payload.task.project_id || matchesCurrentProject(payload.task)) {
          scheduleProjectSync();
        }
      } else if (
        payload.event === 'task_status_changed' ||
        payload.event === 'task_deleted' ||
        payload.event === 'project_updated' ||
        payload.event === 'project_deleted' ||
        payload.event === 'project_access_changed' ||
        (payload.event === 'mandatory_ack_sync' && (
          payload?.action === 'project_access_updated' ||
          payload?.action === 'project_member_removed' ||
          payload?.action === 'project_member_updated'
        ))
      ) {
        scheduleProjectSync();
      }
    });

    return () => {
      window.removeEventListener('task-created', handleLocalTaskEvent);
      window.removeEventListener('task-updated', handleLocalTaskEvent);
      window.removeEventListener('task-deleted', handleLocalTaskEvent);
      window.removeEventListener('ticket-created', scheduleProjectSync);
      window.removeEventListener('project-membership-updated', scheduleProjectSync);
      if (syncTimerRef.current) {
        clearTimeout(syncTimerRef.current);
        syncTimerRef.current = null;
      }
      if (ws) safeCloseWebSocket(ws);
    };
  }, [id, scheduleProjectSync]);

  if (loading) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[400px]">
        <div className="animate-spin rounded-full h-10 w-10 border-b-2 border-primary" />
        <span className="mt-4 font-body-md text-text-secondary">Loading Project Workspace...</span>
      </div>
    );
  }

  if (error || !project) {
    return (
      <div className="bg-surface-card rounded-2xl p-space-2xl border border-error/20 text-center max-w-xl mx-auto my-12 shadow-sm">
        <span className="material-symbols-outlined text-[48px] text-error mb-3">folder_off</span>
        <h2 className="font-headline-md text-headline-md text-text-primary mb-2">Project Not Found</h2>
        <p className="font-body-md text-text-secondary mb-space-lg">
          {error || `The requested project with ID '${id}' could not be loaded.`}
        </p>
        <button
          type="button"
          onClick={() => navigate('/workspace/projects')}
          className="px-5 py-2.5 rounded-lg bg-btn-primary hover:bg-primary-hover text-on-primary font-label-md text-label-md shadow-sm transition-all"
        >
          Return to Projects Listing
        </button>
      </div>
    );
  }

  return (
    <div className="flex flex-col min-h-screen">
      {/* Shared Project Workspace Header & Tabs (Screens 38 & 39) */}
      <ProjectHeaderTabs
        project={project}
        onProjectUpdated={handleProjectUpdated}
      />

      {/* Dynamic Tab View Sub-Routes */}
      <div className="flex-1 pb-space-2xl">
        <Outlet context={{ project, onProjectUpdated: handleProjectUpdated, taskSyncVersion }} />
      </div>
    </div>
  );
};

export default ProjectWorkspacePage;
