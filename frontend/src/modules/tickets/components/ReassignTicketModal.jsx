import React, { useState, useEffect, useRef, useMemo, useCallback, useContext } from 'react';
import { Modal } from '../../../components/common/Modal';
import { AuthContext } from '../../../context/AuthContext';
import { authService } from '../../../services/api';
import { ticketsService } from '../../../services/ticketsService';
import { PRESENCE_CONFIG, PRESENCE_STATUS } from '../../../constants/presence';
import { STATUS_CONFIG } from '../constants/ticketConstants';
import {
  getReviewerRoleLabel,
  getTicketGovernanceActionState,
  isOrganizationOwner,
} from '../utils/ticketPermissions';
import {
  extractApiErrorMessage,
  fetchEligibleTicketMembers,
  formatAttachmentBytes,
} from '../utils/ticketModalHelpers';

/**
 * Screen 67B: Governance Reassignment Modal (Prompt 45)
 * Kept cleanly separate from manual colleague handover (`PassOrReassignModal` in pass mode).
 * Displays Current Assignee -> Proposed New Assignee comparison, eligible active project/org members,
 * prevents duplicate or invalid reassignment, requires reassignment reason (10-1000 chars),
 * and preserves acknowledgment reset, notifications, audit history, and existing SLA lifecycle.
 */
export const ReassignTicketModal = ({
  isOpen,
  onClose,
  ticket,
  onSuccess,
  onUpdated,
  onError,
}) => {
  const authContext = useContext(AuthContext);
  const currentUser = authContext?.user || authService.getCurrentUserSync();

  const [members, setMembers] = useState([]);
  const [loadingMembers, setLoadingMembers] = useState(false);
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedUserId, setSelectedUserId] = useState('');
  const [reason, setReason] = useState('');
  const [handoverNote, setHandoverNote] = useState('');
  const [pendingFiles, setPendingFiles] = useState([]);
  const [submitting, setSubmitting] = useState(false);
  const [localError, setLocalError] = useState(null);

  const submittingRef = useRef(false);
  const fileInputRef = useRef(null);
  const latestTicketRef = useRef(ticket);

  useEffect(() => {
    latestTicketRef.current = ticket;
  }, [ticket]);

  const loadMembers = useCallback(async () => {
    const activeTicket = latestTicketRef.current || ticket;
    if (!activeTicket) return;
    setLoadingMembers(true);
    setLocalError(null);
    try {
      const list = await fetchEligibleTicketMembers(activeTicket, { excludeViewers: true });
      setMembers(list);
    } catch (err) {
      setLocalError(
        extractApiErrorMessage(
          err,
          activeTicket.project_id
            ? 'Failed to load active members of this ticket project.'
            : 'Failed to load active organization members.'
        )
      );
      setMembers([]);
    } finally {
      setLoadingMembers(false);
    }
  }, [ticket?.id, ticket?.project_id]);

  useEffect(() => {
    if (!isOpen || !ticket) return;
    submittingRef.current = false;
    setSearchQuery('');
    setSelectedUserId('');
    setReason('');
    setHandoverNote('');
    setPendingFiles([]);
    setLocalError(null);
    setSubmitting(false);
    loadMembers();
  }, [isOpen, ticket?.id, loadMembers]);

  const {
    reassignEnabled,
    reassignDisabledReason,
  } = useMemo(
    () => getTicketGovernanceActionState(currentUser, ticket),
    [currentUser, ticket]
  );

  const currentAssigneeId = ticket?.assignee_id || '';

  const filteredMembers = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return members.filter((m) => {
      if (!q) return true;
      const name = (m.full_name || m.display_name || '').toLowerCase();
      const email = (m.email || '').toLowerCase();
      const role = (m.role || '').toLowerCase();
      return name.includes(q) || email.includes(q) || role.includes(q);
    });
  }, [members, searchQuery]);

  const uploadSingleFile = useCallback(async (fileItem) => {
    if (!ticket) return;
    setPendingFiles((prev) =>
      prev.map((f) =>
        f.id === fileItem.id ? { ...f, status: 'uploading', progress: 0, error: null } : f
      )
    );
    try {
      const res = await ticketsService.addAttachment(
        ticket.id,
        fileItem.file,
        (evt) => {
          if (evt.total) {
            const pct = Math.round((evt.loaded * 100) / evt.total);
            setPendingFiles((prev) =>
              prev.map((f) => (f.id === fileItem.id ? { ...f, progress: pct } : f))
            );
          }
        },
        { scope: 'pending_comment' }
      );
      setPendingFiles((prev) =>
        prev.map((f) =>
          f.id === fileItem.id
            ? { ...f, status: 'success', progress: 100, attachmentId: res.id }
            : f
        )
      );
    } catch (err) {
      setPendingFiles((prev) =>
        prev.map((f) =>
          f.id === fileItem.id
            ? { ...f, status: 'error', progress: 0, error: extractApiErrorMessage(err, 'Upload failed.') }
            : f
        )
      );
    }
  }, [ticket?.id]);

  const handleFilesAdded = (fileList) => {
    if (!fileList || fileList.length === 0) return;
    const newItems = Array.from(fileList).map((file) => ({
      id: `reassign_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
      file,
      name: file.name,
      size: file.size,
      status: 'uploading',
      progress: 0,
      attachmentId: null,
      error: null,
    }));
    setPendingFiles((prev) => [...prev, ...newItems]);
    newItems.forEach((item) => uploadSingleFile(item));
  };

  if (!isOpen || !ticket) return null;

  const isOwnerActor = isOrganizationOwner(currentUser, ticket);
  const actorRoleLabel = getReviewerRoleLabel(currentUser, ticket);
  const shortRoleLabel = isOwnerActor ? 'Owner' : actorRoleLabel;
  const statusMeta = STATUS_CONFIG[String(ticket.status || 'open').toLowerCase()] || STATUS_CONFIG.open;

  const currentAssignee = ticket.assignee || null;
  const currentAssigneeName =
    currentAssignee?.full_name || currentAssignee?.display_name || currentAssignee?.email || 'Unassigned';

  const selectedMember = members.find((m) => m.id === selectedUserId) || null;
  const isDuplicateAssignee = Boolean(selectedUserId && currentAssigneeId && selectedUserId === currentAssigneeId);

  const combinedReason = [reason.trim(), handoverNote.trim()].filter(Boolean).join(' — ');
  const trimmedReason = reason.trim();
  const isReasonValid = trimmedReason.length >= 10 && combinedReason.length <= 1000;
  const isAnyUploading = pendingFiles.some((f) => f.status === 'uploading');
  const isFormValid = Boolean(
    reassignEnabled &&
      selectedUserId &&
      !isDuplicateAssignee &&
      isReasonValid &&
      !isAnyUploading &&
      !submitting
  );

  const handleSubmit = async (e) => {
    if (e) e.preventDefault();
    if (submittingRef.current || submitting) return;

    if (!reassignEnabled) {
      setLocalError(reassignDisabledReason || 'You are not authorized to reassign this ticket.');
      return;
    }
    if (!selectedUserId) {
      setLocalError('Select an eligible target member.');
      return;
    }
    if (isDuplicateAssignee) {
      setLocalError('Ticket is already assigned to this member. Choose a different assignee.');
      return;
    }
    if (trimmedReason.length < 10) {
      setLocalError('Reassignment reason must be at least 10 characters.');
      return;
    }
    if (combinedReason.length > 1000) {
      setLocalError('Combined reassignment reason and context note cannot exceed 1000 characters.');
      return;
    }

    submittingRef.current = true;
    setSubmitting(true);
    setLocalError(null);

    const attachmentIds = pendingFiles
      .filter((f) => f.status === 'success' && f.attachmentId)
      .map((f) => f.attachmentId);

    try {
      const currentVersion = latestTicketRef.current?.version ?? ticket.version;
      const updated = await ticketsService.reassignTicketByOwner(ticket.id, {
        assignee_id: selectedUserId,
        message: combinedReason,
        reason: trimmedReason,
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
        version: currentVersion,
      });
      onSuccess?.(updated);
      onUpdated?.(updated);
      onClose?.();
    } catch (err) {
      const msg = extractApiErrorMessage(err, 'Failed to reassign ticket.');
      setLocalError(msg);
      onError?.(msg);
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title={`Reassign Ticket (${shortRoleLabel})`}
      subtitle="Transfer operational ownership to another active project member."
      icon="assignment_ind"
      size="lg"
      hasUnsavedChanges={Boolean(selectedUserId || trimmedReason || handoverNote.trim() || pendingFiles.length > 0)}
      footer={
        <div className="flex items-center justify-between w-full gap-3">
          <div className="text-xs text-text-muted truncate">
            {selectedMember ? (
              <span>
                Target:{' '}
                <strong className="text-text-primary">
                  {selectedMember.full_name || selectedMember.email}
                </strong>
              </span>
            ) : (
              <span>Select an eligible active member</span>
            )}
          </div>
          <div className="flex items-center gap-space-sm shrink-0">
            <button
              type="button"
              onClick={onClose}
              disabled={submitting}
              className="h-10 px-space-md bg-surface-card hover:bg-canvas-main text-text-primary font-label-md text-label-md rounded-lg border border-border-subtle shadow-sm transition-colors disabled:opacity-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={handleSubmit}
              disabled={!isFormValid}
              className="h-10 px-space-lg bg-btn-primary hover:bg-primary-hover text-on-primary font-label-md text-label-md font-semibold rounded-lg flex items-center gap-space-xs shadow-md transition-all disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <span className="material-symbols-outlined text-lg">
                {submitting ? 'sync' : 'done_all'}
              </span>
              <span>{submitting ? 'Reassigning...' : 'Reassign Ticket'}</span>
            </button>
          </div>
        </div>
      }
    >
      <div className="space-y-space-md">
        <div className="h-1.5 w-full rounded-full bg-btn-primary" />

        {/* Context Line */}
        <div className="p-space-sm bg-canvas-lavender rounded-lg flex items-center justify-between gap-space-sm">
          <div className="flex items-center gap-space-xs min-w-0">
            <span className="font-mono font-bold text-label-sm text-label-sm text-primary shrink-0">
              {ticket.ticket_number}
            </span>
            <span className="text-text-muted">•</span>
            <span className="font-body-sm text-body-sm text-text-primary truncate">{ticket.title}</span>
          </div>
          <span className={`px-2 py-0.5 rounded-full font-label-sm text-label-sm font-semibold shrink-0 ${statusMeta.badge}`}>
            {statusMeta.label}
          </span>
        </div>

        {!reassignEnabled && (
          <div
            role="alert"
            className="p-3 rounded-lg bg-error-container text-on-error-container font-body-sm text-body-sm flex items-center gap-2"
          >
            <span className="material-symbols-outlined text-base shrink-0">lock</span>
            <span>{reassignDisabledReason}</span>
          </div>
        )}

        {localError && (
          <div
            role="alert"
            aria-live="polite"
            className="p-3 rounded-lg bg-error-container text-on-error-container font-body-sm text-body-sm flex items-start justify-between gap-2"
          >
            <div className="flex items-start gap-2">
              <span className="material-symbols-outlined text-base shrink-0 mt-0.5">error</span>
              <span className="font-semibold">{localError}</span>
            </div>
            <button
              type="button"
              onClick={loadMembers}
              className="px-2 py-0.5 rounded bg-error/20 hover:bg-error/30 text-xs font-semibold underline shrink-0"
            >
              Retry
            </button>
          </div>
        )}

        {/* Ownership Migration Comparison Card */}
        <div className="p-space-md rounded-xl bg-canvas-lavender space-y-space-sm">
          <div className="flex items-center justify-between">
            <span className="font-label-sm text-label-sm uppercase font-semibold tracking-wider text-text-muted">
              Ownership Migration
            </span>
            <span className="font-label-sm text-label-sm text-text-secondary">
              {ticket.ack_status === 'pending' ? 'Acknowledgment Pending' : 'Governance Transfer'}
            </span>
          </div>
          <div className="flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-space-sm bg-surface-card p-space-md rounded-lg shadow-sm">
            {/* Current Assignee */}
            <div className="flex items-center gap-space-sm flex-1 min-w-0">
              <div className="w-10 h-10 rounded-full bg-secondary-container text-on-secondary-container flex items-center justify-center font-label-md font-bold shrink-0">
                {currentAssigneeName.slice(0, 2).toUpperCase()}
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-1">
                  <span className="font-label-md text-label-md font-bold text-text-primary truncate">
                    {currentAssigneeName}
                  </span>
                  <span className="text-label-sm text-text-muted">(Current)</span>
                </div>
                <p className="font-body-sm text-body-sm text-text-secondary truncate capitalize">
                  {currentAssignee?.role || (currentAssignee ? 'Assignee' : 'No holder')}
                </p>
              </div>
            </div>

            <div className="w-8 h-8 rounded-full bg-surface-container flex items-center justify-center text-primary shrink-0 self-center">
              <span className="material-symbols-outlined text-lg">arrow_forward</span>
            </div>

            {/* Proposed New Assignee */}
            <div className="flex items-center gap-space-sm flex-1 min-w-0">
              <div className="w-10 h-10 rounded-full bg-primary-container text-on-primary flex items-center justify-center font-label-md font-bold shrink-0">
                {selectedMember
                  ? (selectedMember.full_name || selectedMember.email || 'U').slice(0, 2).toUpperCase()
                  : '?'}
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="font-label-md text-label-md font-bold text-primary truncate">
                    {selectedMember
                      ? selectedMember.full_name || selectedMember.email
                      : 'Select Member'}
                  </span>
                  {selectedMember && (
                    <span className="font-label-sm text-label-sm px-1.5 py-0.2 bg-primary/10 text-primary rounded font-semibold">
                      New
                    </span>
                  )}
                </div>
                <p className="font-body-sm text-body-sm text-text-secondary truncate capitalize">
                  {selectedMember ? selectedMember.role || 'member' : 'Awaiting selection'}
                </p>
              </div>
            </div>
          </div>
        </div>

        {/* Eligible Active Members Selector */}
        <div className="space-y-1.5">
          <div className="flex items-center justify-between font-label-md text-label-md text-text-primary">
            <label htmlFor="reassign-member-search">
              Eligible Active Members <span className="text-severity-blocker">*</span>
            </label>
            <span className="font-label-sm text-label-sm text-text-muted">
              {filteredMembers.length} active {filteredMembers.length === 1 ? 'member' : 'members'}
            </span>
          </div>

          <div className="relative">
            <span className="material-symbols-outlined absolute left-3 top-2.5 text-text-muted text-lg pointer-events-none">
              search
            </span>
            <input
              id="reassign-member-search"
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search active colleagues by name, email, or role..."
              className="w-full pl-9 pr-3 py-2 bg-canvas-main rounded-lg border border-border-subtle font-body-sm text-body-sm text-text-primary placeholder:text-text-muted outline-none focus:border-primary"
            />
          </div>

          <div
            role="radiogroup"
            aria-label="Select new assignee"
            className="max-h-44 overflow-y-auto space-y-1 rounded-lg border border-border-subtle p-1 bg-surface-container-lowest"
          >
            {loadingMembers ? (
              <div className="flex items-center justify-center py-6 text-text-muted text-body-sm">
                <span className="material-symbols-outlined text-lg animate-spin mr-2">sync</span>
                <span>Loading eligible project members...</span>
              </div>
            ) : filteredMembers.length === 0 ? (
              <div className="text-center py-6 text-text-muted text-body-sm">
                {searchQuery
                  ? `No active members found matching "${searchQuery}".`
                  : 'No eligible active members found.'}
              </div>
            ) : (
              filteredMembers.map((member) => {
                const isCurrent = Boolean(currentAssigneeId && member.id === currentAssigneeId);
                const isSelected = selectedUserId === member.id;
                const presenceStatus = (member.presence || 'offline').toLowerCase();
                const presenceCfg = PRESENCE_CONFIG[presenceStatus] || PRESENCE_CONFIG[PRESENCE_STATUS.OFFLINE];
                const dotColor = presenceCfg?.dotClass || 'bg-gray-400';

                return (
                  <button
                    key={member.id}
                    type="button"
                    role="radio"
                    aria-checked={isSelected}
                    disabled={isCurrent || !reassignEnabled}
                    onClick={() => {
                      setSelectedUserId(member.id);
                      setLocalError(null);
                    }}
                    className={`w-full flex items-center justify-between p-2 rounded-lg text-left transition-all ${
                      isCurrent
                        ? 'opacity-55 cursor-not-allowed bg-canvas-main'
                        : isSelected
                        ? 'bg-primary-container text-on-primary-container ring-1 ring-primary'
                        : 'hover:bg-canvas-lavender text-text-primary'
                    }`}
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      <div className="relative shrink-0">
                        <div className="w-8 h-8 rounded-full bg-surface-container-high flex items-center justify-center font-label-sm text-label-sm font-bold uppercase text-text-primary">
                          {(member.full_name || member.email || 'U').slice(0, 2).toUpperCase()}
                        </div>
                        <span
                          className={`absolute -bottom-0.5 -right-0.5 w-2.5 h-2.5 rounded-full ${dotColor} ring-2 ring-surface-card`}
                        />
                      </div>
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-label-md text-label-md font-semibold truncate">
                            {member.full_name || member.display_name || member.email}
                          </span>
                          <span className="px-1.5 py-0.2 rounded text-[11px] font-medium bg-canvas-lavender text-text-secondary capitalize">
                            {member.role || 'member'}
                          </span>
                          {isCurrent && (
                            <span className="px-1.5 py-0.2 rounded text-[10px] font-semibold bg-status-closed/15 text-text-muted">
                              Current Assignee
                            </span>
                          )}
                        </div>
                        <p className="text-xs text-text-muted truncate">{member.email}</p>
                      </div>
                    </div>

                    <div className="shrink-0 pl-2">
                      {isSelected && (
                        <span className="w-5 h-5 rounded-full bg-primary text-on-primary flex items-center justify-center">
                          <span className="material-symbols-outlined text-xs">check</span>
                        </span>
                      )}
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>

        {/* Mandatory Reason for Reassignment */}
        <div className="space-y-1">
          <div className="flex items-center justify-between">
            <label htmlFor="reassign-reason-input" className="font-label-md text-label-md text-text-primary">
              Reason for Reassignment <span className="text-severity-blocker">*</span>
            </label>
            <span
              className={`font-mono text-xs ${
                trimmedReason.length === 0
                  ? 'text-text-muted'
                  : trimmedReason.length < 10
                  ? 'text-severity-blocker font-semibold'
                  : 'text-status-resolved font-medium'
              }`}
            >
              {trimmedReason.length} chars (min 10)
            </span>
          </div>
          <input
            id="reassign-reason-input"
            type="text"
            disabled={!reassignEnabled}
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="e.g. Domain ownership transferred to backend SRE lead for gateway mitigation..."
            className="w-full h-10 px-space-md bg-canvas-lavender rounded-lg border border-border-subtle font-body-sm text-body-sm text-text-primary focus:outline-none focus:bg-surface-card focus:border-primary"
            required
          />
        </div>

        {/* Optional Handover Context & Attachments */}
        <div className="space-y-1.5">
          <div className="flex items-center justify-between">
            <label htmlFor="reassign-context-note" className="font-label-md text-label-md text-text-primary">
              Operational Context Note (Optional)
            </label>
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-canvas-lavender hover:bg-surface-container text-primary font-label-sm text-xs font-semibold"
            >
              <span className="material-symbols-outlined text-xs">attach_file</span>
              <span>Attach File</span>
            </button>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) handleFilesAdded(e.target.files);
                e.target.value = '';
              }}
            />
          </div>
          <textarea
            id="reassign-context-note"
            rows={2}
            disabled={!reassignEnabled}
            value={handoverNote}
            onChange={(e) => setHandoverNote(e.target.value)}
            placeholder="Optional operational context or instructions for the new assignee..."
            className="w-full p-space-sm bg-canvas-lavender rounded-lg border border-border-subtle font-body-sm text-body-sm text-text-primary focus:outline-none focus:bg-surface-card focus:border-primary resize-none"
          />
          {pendingFiles.length > 0 && (
            <div className="space-y-1 pt-1">
              {pendingFiles.map((f) => (
                <div
                  key={f.id}
                  className="flex items-center justify-between gap-2 px-2.5 py-1.5 rounded bg-surface-card border border-border-subtle text-xs"
                >
                  <span className="truncate text-text-primary">{f.name} ({formatAttachmentBytes(f.size)})</span>
                  <div className="flex items-center gap-2 shrink-0">
                    <span className={f.status === 'error' ? 'text-severity-blocker' : 'text-status-resolved'}>
                      {f.status === 'uploading' ? `${f.progress}%` : f.status === 'error' ? f.error : 'Ready'}
                    </span>
                    <button
                      type="button"
                      onClick={() => setPendingFiles((prev) => prev.filter((item) => item.id !== f.id))}
                      className="text-text-muted hover:text-severity-blocker"
                    >
                      <span className="material-symbols-outlined text-xs">close</span>
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Acknowledgment Reset & SLA Preservation Notice */}
        <div className="p-space-sm rounded-lg bg-status-wip/10 border border-status-wip/30 flex items-start gap-2.5">
          <span className="material-symbols-outlined text-status-wip text-base mt-0.5 shrink-0">info</span>
          <p className="font-body-sm text-body-sm text-text-secondary leading-snug">
            Reassigning resets acknowledgment to <strong className="text-text-primary">Pending</strong> (unless self-assigned), notifies both <strong className="text-text-primary">{currentAssigneeName}</strong> and the new assignee, records a governance handoff &amp; audit entry, and preserves existing SLA deadlines and snapshots.
          </p>
        </div>
      </div>
    </Modal>
  );
};

export default ReassignTicketModal;
