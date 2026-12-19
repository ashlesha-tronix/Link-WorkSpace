import React, { useState, useEffect } from 'react';
import { Link } from 'react-router-dom';
import { filesService } from '../../../services/filesService';
import { authService, resolveApiUrl, getApiErrorMessage } from '../../../services/api';
import { canDeleteProjectFile } from '../../roles-permissions/constants/roleDefinitions';
import ConfirmationDialog from '../../design-system/components/ConfirmationDialog';
import {
  formatFileSizeLabel,
  getSafePreviewKind,
  isExternalLinkFile,
} from '../../projects/utils/fileHelpers';

export const FilePreviewDrawer = ({ file, project = null, isOpen, onClose, onFileDeleted }) => {
  const currentUser = authService.getCurrentUserSync();
  const resolvedProject = project || file?.project || null;
  const isLibraryItem = Boolean(file?.uid || file?.source_kind);
  const canDelete = isLibraryItem
    ? Boolean(file?.can_delete)
    : canDeleteProjectFile(currentUser, file, resolvedProject);

  const [isDeleting, setIsDeleting] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deleteError, setDeleteError] = useState(null);
  const [copied, setCopied] = useState(false);
  const [zoomLevel, setZoomLevel] = useState(100);
  const [rotation, setRotation] = useState(0);

  // Authenticated preview state
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState(null);
  const [previewBlobUrl, setPreviewBlobUrl] = useState(null);
  const [previewText, setPreviewText] = useState(null);

  const previewKind = getSafePreviewKind(file);
  const isExternal = isExternalLinkFile(file);
  const activeKey = file?.uid || file?.id;

  useEffect(() => {
    setZoomLevel(100);
    setRotation(0);
    setDeleteError(null);
    setConfirmDeleteOpen(false);
  }, [activeKey]);

  useEffect(() => {
    let active = true;
    let createdObjectUrl = null;

    setPreviewBlobUrl(null);
    setPreviewText(null);
    setPreviewError(null);

    if (!isOpen || !file || previewKind === 'external' || previewKind === 'unsupported') {
      setPreviewLoading(false);
      return;
    }

    const loadPreview = async () => {
      try {
        setPreviewLoading(true);
        if (previewKind === 'text') {
          const text = isLibraryItem
            ? await filesService.fetchLibraryPreviewText(file.uid)
            : await filesService.fetchPreviewText(file.id);
          if (active) setPreviewText(typeof text === 'string' ? text : String(text ?? ''));
        } else {
          const blob = isLibraryItem
            ? await filesService.fetchLibraryPreviewBlob(file.uid)
            : await filesService.fetchPreviewBlob(file.id);
          createdObjectUrl = window.URL.createObjectURL(blob);
          if (active) setPreviewBlobUrl(createdObjectUrl);
        }
      } catch (err) {
        if (active) {
          setPreviewError(getApiErrorMessage(err, 'Preview could not be loaded.'));
        }
      } finally {
        if (active) setPreviewLoading(false);
      }
    };

    loadPreview();

    return () => {
      active = false;
      if (createdObjectUrl) {
        window.URL.revokeObjectURL(createdObjectUrl);
      }
    };
  }, [isOpen, activeKey, previewKind, isLibraryItem]);

  if (!isOpen || !file) return null;

  const handleConfirmDelete = async () => {
    try {
      setIsDeleting(true);
      setDeleteError(null);
      if (isLibraryItem) {
        await filesService.deleteLibraryFile(file.uid);
      } else {
        await filesService.deleteFile(file.id);
      }
      setConfirmDeleteOpen(false);
      onFileDeleted?.(activeKey);
      onClose();
    } catch (err) {
      setDeleteError(getApiErrorMessage(err, 'Failed to delete file'));
      setConfirmDeleteOpen(false);
    } finally {
      setIsDeleting(false);
    }
  };

  const handleDownload = () => {
    if (isLibraryItem) {
      filesService.downloadLibraryFile(file.uid, file.name);
    } else {
      filesService.downloadFile(file.id, file.name);
    }
  };

  const getFileIcon = (type, name = '') => {
    if (isExternal) return { icon: 'link', color: 'text-primary', bg: 'bg-primary-fixed' };
    const ext = name.split('.').pop()?.toLowerCase();
    if (ext === 'pdf') return { icon: 'picture_as_pdf', color: 'text-severity-blocker', bg: 'bg-red-100' };
    if (['png', 'jpg', 'jpeg', 'webp', 'gif', 'svg'].includes(ext))
      return { icon: 'image', color: 'text-primary', bg: 'bg-purple-100' };
    if (['xls', 'xlsx', 'csv'].includes(ext))
      return { icon: 'table_chart', color: 'text-status-resolved', bg: 'bg-green-100' };
    if (ext === 'pcap') return { icon: 'lan', color: 'text-status-open', bg: 'bg-blue-100' };
    return { icon: 'description', color: 'text-text-secondary', bg: 'bg-gray-100' };
  };

  const iconMeta = getFileIcon(file.file_type, file.name);
  const uploader = file.uploader || { full_name: 'Team Member', email: '' };
  const uploaderDisplayName = uploader.display_name || uploader.full_name || 'Team Member';
  const uploaderInitials = uploaderDisplayName.slice(0, 2).toUpperCase();
  const projectLabel = resolvedProject?.name
    ? `${resolvedProject.name}${resolvedProject.key ? ` (${resolvedProject.key})` : ''}`
    : file.project_id || 'Workspace Task';
  const resourcePath =
    file.resource_path ||
    (resolvedProject?.id ? `/workspace/projects/${resolvedProject.id}/files` : '/workspace/files');
  const sourceLabel = file.source_label || (isExternal ? 'External Link' : 'Project File');

  const handleCopyLink = () => {
    let target = window.location.href;
    if (isExternal && file.file_url) {
      target = file.file_url;
    } else if (typeof window !== 'undefined' && resourcePath) {
      target = `${window.location.origin}${resourcePath}`;
    }
    navigator.clipboard?.writeText(target);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <>
      <div className="fixed inset-y-0 right-0 w-full max-w-[480px] bg-surface-card border-l border-border-subtle shadow-2xl z-50 flex flex-col transform transition-transform duration-300 ease-in-out">
        {/* Drawer Header */}
        <div className="px-5 py-4 border-b border-border-subtle flex items-center justify-between bg-canvas-lavender/60">
          <div className="flex items-center gap-2 truncate pr-2">
            <span className={`material-symbols-outlined text-xl shrink-0 ${iconMeta.color}`}>
              {iconMeta.icon}
            </span>
            <h3 className="text-xs font-bold text-text-primary truncate" title={file.name}>
              {file.name}
            </h3>
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {previewKind === 'image' && (
              <>
                <button
                  type="button"
                  onClick={() => setZoomLevel((z) => Math.min(z + 25, 200))}
                  className="p-1.5 text-text-secondary hover:text-text-primary hover:bg-surface-container rounded cursor-pointer"
                  title="Zoom In"
                >
                  <span className="material-symbols-outlined text-base">zoom_in</span>
                </button>
                <button
                  type="button"
                  onClick={() => setZoomLevel((z) => Math.max(z - 25, 50))}
                  className="p-1.5 text-text-secondary hover:text-text-primary hover:bg-surface-container rounded cursor-pointer"
                  title="Zoom Out"
                >
                  <span className="material-symbols-outlined text-base">zoom_out</span>
                </button>
                <button
                  type="button"
                  onClick={() => setRotation((r) => (r + 90) % 360)}
                  className="p-1.5 text-text-secondary hover:text-text-primary hover:bg-surface-container rounded cursor-pointer"
                  title="Rotate 90°"
                >
                  <span className="material-symbols-outlined text-base">rotate_right</span>
                </button>
                <div className="h-4 w-px bg-border-subtle mx-1" />
              </>
            )}
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 text-text-secondary hover:text-text-primary hover:bg-surface-container rounded cursor-pointer"
              title="Close Preview"
            >
              <span className="material-symbols-outlined text-lg">close</span>
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-5 space-y-6">
          {/* Preview Viewport */}
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs text-text-secondary">
              <span className="font-semibold uppercase tracking-wider text-[11px]">
                {isExternal ? 'External Resource Link' : 'File Inspector Preview'}
              </span>
              {previewKind === 'image' && (
                <span className="bg-surface-container px-2 py-0.5 rounded text-[10px] font-mono">
                  Zoom: {zoomLevel}%
                </span>
              )}
            </div>

            <div className="border border-border-subtle rounded-xl bg-canvas-lavender/30 p-3 shadow-inner relative overflow-hidden flex flex-col items-center justify-center min-h-[240px]">
              {isExternal ? (
                <div className="text-center p-4 space-y-2 max-w-full">
                  <div className="w-12 h-12 rounded-xl bg-primary-fixed text-primary flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-2xl">open_in_new</span>
                  </div>
                  <p className="text-xs font-semibold text-text-primary">External Link (Not Hosted Locally)</p>
                  <p className="text-[11px] text-text-secondary break-all px-2">{file.file_url}</p>
                </div>
              ) : previewLoading ? (
                <div className="flex items-center gap-2 text-xs text-text-secondary">
                  <div className="animate-spin rounded-full h-5 w-5 border-b-2 border-primary" />
                  <span>Loading secure preview...</span>
                </div>
              ) : previewError ? (
                <div className="text-center p-4 space-y-1.5">
                  <span className="material-symbols-outlined text-2xl text-text-muted">visibility_off</span>
                  <p className="text-xs font-semibold text-text-primary">Preview unavailable</p>
                  <p className="text-[11px] text-text-secondary">{previewError}</p>
                </div>
              ) : previewKind === 'image' && previewBlobUrl ? (
                <img
                  src={previewBlobUrl}
                  alt={file.name}
                  style={{
                    transform: `scale(${zoomLevel / 100}) rotate(${rotation}deg)`,
                    transformOrigin: 'center',
                  }}
                  className="max-h-[300px] max-w-full object-contain rounded transition-transform duration-150"
                />
              ) : previewKind === 'pdf' && previewBlobUrl ? (
                <iframe
                  title={file.name}
                  src={previewBlobUrl}
                  className="w-full h-[320px] rounded-lg border border-border-subtle bg-white"
                />
              ) : previewKind === 'text' && previewText !== null ? (
                <pre className="w-full max-h-[320px] overflow-auto text-[11px] font-mono text-text-primary bg-surface-card p-3 rounded-lg border border-border-subtle whitespace-pre-wrap break-words text-left">
                  {previewText.slice(0, 50000)}
                </pre>
              ) : (
                <div className="text-center p-4 space-y-2">
                  <div className={`w-14 h-14 rounded-xl ${iconMeta.bg} flex items-center justify-center ${iconMeta.color} mx-auto shadow-xs`}>
                    <span className="material-symbols-outlined text-3xl">{iconMeta.icon}</span>
                  </div>
                  <p className="text-xs font-semibold text-text-primary">Inline preview disabled for safety</p>
                  <p className="text-[11px] text-text-secondary max-w-xs">
                    Download this file to inspect it locally. Active formats such as SVG, archives, and Office binaries are not rendered inline.
                  </p>
                </div>
              )}
            </div>
          </div>

          {/* File Specifications */}
          <div className="space-y-3">
            <span className="font-semibold uppercase tracking-wider text-[11px] text-text-secondary block">
              File Specifications
            </span>

            <div className="bg-canvas-main rounded-xl p-4 border border-border-subtle space-y-3 text-xs">
              <div className="flex items-center justify-between gap-2">
                <span className="text-text-muted">Source</span>
                <div className="flex items-center gap-1.5">
                  {file.is_internal && (
                    <span className="px-2 py-0.5 rounded-full text-[10px] font-bold uppercase bg-amber-100 text-amber-800">
                      Internal
                    </span>
                  )}
                  <span
                    className={`px-2 py-0.5 rounded-full text-[10px] font-bold uppercase ${
                      isExternal
                        ? 'bg-primary-fixed text-primary'
                        : 'bg-status-resolved/15 text-status-resolved'
                    }`}
                  >
                    {sourceLabel}
                  </span>
                </div>
              </div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-text-muted">Project</span>
                {resolvedProject?.id ? (
                  <Link
                    to={`/workspace/projects/${resolvedProject.id}/files`}
                    onClick={onClose}
                    className="font-semibold text-primary hover:underline truncate"
                  >
                    {projectLabel}
                  </Link>
                ) : (
                  <span className="font-semibold text-text-primary truncate">{projectLabel}</span>
                )}
              </div>
              {file.resource_type && file.resource_type !== 'project' && file.resource_id && (
                <div className="flex items-center justify-between gap-2">
                  <span className="text-text-muted">Original Resource</span>
                  <Link
                    to={resourcePath}
                    onClick={onClose}
                    className="font-semibold text-primary hover:underline truncate flex items-center gap-1 max-w-[240px]"
                  >
                    <span className="truncate">
                      {file.resource_ref ? `${file.resource_ref}` : ''}
                      {file.resource_title ? `${file.resource_ref ? ' · ' : ''}${file.resource_title}` : 'Open Resource'}
                    </span>
                    <span className="material-symbols-outlined text-[13px] shrink-0">open_in_new</span>
                  </Link>
                </div>
              )}
              <div className="flex items-center justify-between">
                <span className="text-text-muted">File Type</span>
                <span className="font-semibold text-text-primary uppercase">{file.file_type || 'Document'}</span>
              </div>
              <div className="flex items-center justify-between">
                <span className="text-text-muted">Storage Size</span>
                <span className="font-semibold text-text-primary">{formatFileSizeLabel(file)}</span>
              </div>
              <div className="flex items-center justify-between">
                <span className="text-text-muted">Uploaded Date</span>
                <span className="font-medium text-text-secondary">
                  {file.created_at ? new Date(file.created_at).toLocaleString() : 'N/A'}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span className="text-text-muted">Linked Deliverable</span>
                <span className="font-semibold text-primary font-mono">
                  {file.linked_task_number ? `#${file.linked_task_number}` : 'None'}
                </span>
              </div>
            </div>
          </div>

          {/* Uploader */}
          <div className="space-y-3">
            <span className="font-semibold uppercase tracking-wider text-[11px] text-text-secondary block">
              Contributor Attribution
            </span>

            <div className="flex items-center gap-3 p-3 bg-canvas-main rounded-xl border border-border-subtle">
              {uploader.avatar_url ? (
                <img
                  src={resolveApiUrl(uploader.avatar_url)}
                  alt={uploaderDisplayName}
                  className="w-10 h-10 rounded-full object-cover"
                />
              ) : (
                <div className="w-10 h-10 rounded-full bg-primary-fixed text-primary font-bold text-xs flex items-center justify-center shrink-0">
                  {uploaderInitials}
                </div>
              )}
              <div className="flex flex-col truncate">
                <span className="font-label-md text-text-primary font-bold truncate">{uploaderDisplayName}</span>
                {uploader.email && (
                  <span className="font-body-sm text-text-muted truncate">{uploader.email}</span>
                )}
              </div>
            </div>
          </div>
        </div>

        {deleteError && (
          <div className="mx-4 mt-2 px-3 py-2 bg-red-50 border border-red-200 text-red-700 text-xs rounded-lg flex items-center justify-between">
            <span>{deleteError}</span>
            <button type="button" onClick={() => setDeleteError(null)} className="ml-2 text-red-500 hover:text-red-700">
              <span className="material-symbols-outlined text-sm">close</span>
            </button>
          </div>
        )}

        {/* Footer */}
        <div className="p-4 border-t border-border-subtle bg-canvas-lavender/40 flex items-center justify-between gap-2">
          {canDelete ? (
            <button
              type="button"
              onClick={() => setConfirmDeleteOpen(true)}
              disabled={isDeleting}
              className="p-2 text-severity-blocker hover:bg-error-container/20 rounded-lg transition-colors flex items-center gap-1 font-label-md text-label-md cursor-pointer"
            >
              <span className="material-symbols-outlined text-[18px]">delete</span>
              <span>Delete</span>
            </button>
          ) : (
            <Link
              to={resourcePath}
              onClick={onClose}
              className="text-xs font-semibold text-primary hover:underline flex items-center gap-1"
            >
              <span className="material-symbols-outlined text-[15px]">open_in_new</span>
              <span>Open Origin</span>
            </Link>
          )}

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={handleCopyLink}
              className="px-3 py-2 bg-surface-card hover:bg-canvas-lavender text-text-primary border border-border-subtle rounded-lg font-label-md text-label-md flex items-center gap-1.5 transition-all shadow-sm cursor-pointer"
            >
              <span className="material-symbols-outlined text-[16px]">{copied ? 'check' : 'link'}</span>
              <span>{copied ? 'Copied!' : 'Copy Link'}</span>
            </button>
            {isExternal ? (
              <a
                href={file.file_url}
                target="_blank"
                rel="noopener noreferrer"
                className="px-4 py-2 bg-btn-primary hover:bg-primary-hover text-on-primary rounded-lg font-label-md text-label-md flex items-center gap-1.5 transition-all shadow-sm cursor-pointer"
              >
                <span className="material-symbols-outlined text-[16px]">open_in_new</span>
                <span>Open Link</span>
              </a>
            ) : (
              <button
                type="button"
                onClick={handleDownload}
                className="px-4 py-2 bg-btn-primary hover:bg-primary-hover text-on-primary rounded-lg font-label-md text-label-md flex items-center gap-1.5 transition-all shadow-sm cursor-pointer"
              >
                <span className="material-symbols-outlined text-[16px]">download</span>
                <span>Download</span>
              </button>
            )}
          </div>
        </div>
      </div>

      <ConfirmationDialog
        isOpen={confirmDeleteOpen}
        onClose={() => setConfirmDeleteOpen(false)}
        onConfirm={handleConfirmDelete}
        title="Delete File"
        description={`Are you sure you want to permanently delete "${file.name}"? This action is recorded in the audit log and cannot be undone.`}
        variant="danger"
        confirmText="Delete File"
        isLoading={isDeleting}
      />
    </>
  );
};

export default FilePreviewDrawer;
