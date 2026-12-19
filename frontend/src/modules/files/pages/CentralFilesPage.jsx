import React, { useState, useEffect, useMemo, useRef } from 'react';
import { Link } from 'react-router-dom';
import { filesService } from '../../../services/filesService';
import { projectsService } from '../../../services/projectsService';
import FileUploadModal from '../components/FileUploadModal';
import FilePreviewDrawer from '../components/FilePreviewDrawer';
import { authService } from '../../../services/api';
import ErrorState from '../../design-system/components/ErrorState';
import EmptyState from '../../design-system/components/EmptyState';
import { resolveCollectionViewState, COLLECTION_STATES } from '../../../utils/emptyStateResolver';
import { canWriteInProject, getEffectiveOrgRole } from '../../roles-permissions/constants/roleDefinitions';

const SOURCE_TABS = [
  { id: 'all', label: 'All Files', key: null },
  { id: 'project_file', label: 'Project Files', key: 'project_file' },
  { id: 'task', label: 'Tasks', key: 'task' },
  { id: 'ticket', label: 'Tickets', key: 'ticket' },
  { id: 'discussion', label: 'Discussions', key: 'discussion' },
];

const TYPE_PILLS = [
  { id: 'all', label: 'All Types' },
  { id: 'document', label: 'PDF & Docs' },
  { id: 'media', label: 'Images & Media' },
  { id: 'schema', label: 'Packet Traces & Schemas' },
  { id: 'design', label: 'Design' },
  { id: 'archive', label: 'Archives' },
];

const SOURCE_BADGE_STYLES = {
  project_file: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  external_link: 'bg-primary-fixed text-primary border-primary/20',
  task_attachment: 'bg-indigo-50 text-indigo-700 border-indigo-200',
  ticket_attachment: 'bg-blue-50 text-blue-700 border-blue-200',
  ticket_comment: 'bg-sky-50 text-sky-700 border-sky-200',
  ticket_handoff: 'bg-amber-50 text-amber-800 border-amber-200',
  discussion_post: 'bg-violet-50 text-violet-700 border-violet-200',
  discussion_reply: 'bg-purple-50 text-purple-700 border-purple-200',
};

export const CentralFilesPage = () => {
  const [files, setFiles] = useState([]);
  const [stats, setStats] = useState(null);
  const [availableUploaders, setAvailableUploaders] = useState([]);
  const [total, setTotal] = useState(0);
  const [totalPages, setTotalPages] = useState(1);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [isRetrying, setIsRetrying] = useState(false);

  const [searchInput, setSearchInput] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [selectedSource, setSelectedSource] = useState('all');
  const [selectedType, setSelectedType] = useState('all');
  const [selectedProject, setSelectedProject] = useState('all');
  const [selectedUploader, setSelectedUploader] = useState('all');
  const [sortBy, setSortBy] = useState('recent');
  const [viewMode, setViewMode] = useState('table');
  const [reloadNonce, setReloadNonce] = useState(0);

  const [isUploadModalOpen, setIsUploadModalOpen] = useState(false);
  const [selectedFileForPreview, setSelectedFileForPreview] = useState(null);
  const [projectList, setProjectList] = useState([]);

  const abortRef = useRef(null);
  const lastFetchedParamsRef = useRef(null);

  const currentUser = authService.getCurrentUserSync();
  const userRole = getEffectiveOrgRole(currentUser);
  const canUpload =
    userRole !== 'viewer' ||
    projectList.some((p) => canWriteInProject(currentUser, p));

  useEffect(() => {
    projectsService
      .getProjects()
      .then((data) => {
        const list = Array.isArray(data) ? data : data?.items || [];
        setProjectList(list);
      })
      .catch(() => {
        setProjectList([]);
      });
  }, []);

  // Debounce search input (~350ms) and reset page cleanly
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedSearch((prev) => {
        const next = searchInput.trim();
        if (prev !== next) {
          setPage(1);
        }
        return next;
      });
    }, 350);
    return () => clearTimeout(timer);
  }, [searchInput]);

  const projectMap = useMemo(() => {
    const map = {};
    for (const p of projectList) {
      map[p.id] = p.name;
    }
    return map;
  }, [projectList]);

  useEffect(() => {
    let active = true;
    if (abortRef.current) {
      abortRef.current.abort();
    }
    const controller = new AbortController();
    abortRef.current = controller;

    const params = {
      page,
      page_size: pageSize,
      sort_by: sortBy,
    };
    if (debouncedSearch) params.search = debouncedSearch;
    if (selectedSource !== 'all') params.source = selectedSource;
    if (selectedType !== 'all') params.file_type = selectedType;
    if (selectedProject !== 'all') params.project_id = selectedProject;
    if (selectedUploader !== 'all') params.uploader_id = selectedUploader;

    lastFetchedParamsRef.current = params;

    const fetchLibrary = async () => {
      try {
        setLoading(true);
        setError(null);
        const data = await filesService.listLibraryFiles(params, { signal: controller.signal });
        if (!active) return;
        setFiles(Array.isArray(data?.items) ? data.items : []);
        setTotal(Number(data?.total ?? 0));
        setTotalPages(Math.max(1, Number(data?.total_pages ?? 1)));
        if (data?.stats) setStats(data.stats);
        setAvailableUploaders(Array.isArray(data?.available_uploaders) ? data.available_uploaders : []);
      } catch (err) {
        if (!active) return;
        if (
          err?.code === 'ERR_CANCELED' ||
          err?.name === 'CanceledError' ||
          err?.name === 'AbortError'
        ) {
          return;
        }
        console.error('Failed to load central files library:', err);
        setError(err);
      } finally {
        if (active) {
          setLoading(false);
          setIsRetrying(false);
        }
      }
    };

    fetchLibrary();

    return () => {
      active = false;
      controller.abort();
    };
  }, [
    page,
    pageSize,
    debouncedSearch,
    selectedSource,
    selectedType,
    selectedProject,
    selectedUploader,
    sortBy,
    reloadNonce,
  ]);

  const handleRetry = () => {
    setIsRetrying(true);
    setReloadNonce((n) => n + 1);
  };

  const handleFileUploaded = () => {
    setPage(1);
    setReloadNonce((n) => n + 1);
  };

  const handleFileDeleted = (deletedUid) => {
    setFiles((prev) => prev.filter((f) => (f.uid || f.id) !== deletedUid));
    if ((selectedFileForPreview?.uid || selectedFileForPreview?.id) === deletedUid) {
      setSelectedFileForPreview(null);
    }
    setReloadNonce((n) => n + 1);
  };

  const handleResetFilters = () => {
    setSearchInput('');
    setDebouncedSearch('');
    setSelectedSource('all');
    setSelectedType('all');
    setSelectedProject('all');
    setSelectedUploader('all');
    setPage(1);
  };

  const formatBytes = (bytes) => {
    if (!bytes || bytes <= 0) return '0 B';
    const k = 1024;
    const sizes = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return `${parseFloat((bytes / Math.pow(k, i)).toFixed(1))} ${sizes[i]}`;
  };

  const getFileIcon = (type, name = '') => {
    const ext = name.split('.').pop()?.toLowerCase();
    if (ext === 'pdf') return { icon: 'picture_as_pdf', color: 'text-severity-blocker', bg: 'bg-red-100' };
    if (['png', 'jpg', 'jpeg', 'webp', 'svg', 'gif'].includes(ext))
      return { icon: 'image', color: 'text-primary', bg: 'bg-purple-100' };
    if (['xls', 'xlsx', 'csv'].includes(ext))
      return { icon: 'table_chart', color: 'text-status-resolved', bg: 'bg-green-100' };
    if (ext === 'pcap') return { icon: 'lan', color: 'text-status-open', bg: 'bg-blue-100' };
    return { icon: 'description', color: 'text-text-secondary', bg: 'bg-canvas-lavender' };
  };

  const hasActiveFilters =
    selectedSource !== 'all' ||
    selectedType !== 'all' ||
    selectedProject !== 'all' ||
    selectedUploader !== 'all';

  const startIndex = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const endIndex = Math.min(total, (page - 1) * pageSize + files.length);
  const statsScopeText =
    selectedProject !== 'all'
      ? `Scoped to ${projectMap[selectedProject] || 'selected project'} (all sources)`
      : 'Across all authorized organization sources (unaffected by search/type filters)';

  return (
    <div className="w-full flex flex-col space-y-6">
      {/* Page Header */}
      <div className="flex flex-wrap justify-between items-center gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-text-primary text-3xl font-headline-xl font-bold tracking-tight">
            Files & Documents
          </h1>
          <p className="text-text-secondary font-body-md text-body-md">
            Unified authorized file library across project repositories, tasks, tickets, handoffs, and team discussions.
          </p>
        </div>
        {canUpload && (
          <button
            onClick={() => setIsUploadModalOpen(true)}
            type="button"
            className="h-10 px-4 bg-btn-primary hover:bg-primary-hover text-on-primary font-label-md text-label-md font-bold rounded-lg transition flex items-center gap-1.5 shadow-sm cursor-pointer"
          >
            <span className="material-symbols-outlined text-[18px]">add</span>
            <span>Upload Document</span>
          </button>
        )}
      </div>

      {/* Storage and File Bento Metric Cards */}
      <div className="space-y-1.5">
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {loading && !stats ? (
            <>
              {[1, 2, 3, 4].map((i) => (
                <div key={i} className="flex flex-col gap-2 rounded-xl p-6 bg-surface-card border border-border-subtle shadow-sm animate-pulse">
                  <div className="h-4 w-24 bg-[#E8E6FE]/50 rounded" />
                  <div className="h-7 w-32 bg-[#E8E6FE]/50 rounded mt-1" />
                </div>
              ))}
            </>
          ) : (
            <>
              <div className="flex flex-col gap-2 rounded-xl p-6 bg-surface-card border border-border-subtle shadow-sm">
                <p className="text-text-secondary text-sm font-medium">Total Storage Used</p>
                <p className="text-text-primary text-2xl font-bold tracking-tight">
                  {stats?.total_storage_formatted || formatBytes(stats?.total_bytes ?? 0)}
                </p>
              </div>
              <div className="flex flex-col gap-2 rounded-xl p-6 bg-surface-card border border-border-subtle shadow-sm">
                <p className="text-text-secondary text-sm font-medium">Total Authorized Files</p>
                <p className="text-text-primary text-2xl font-bold tracking-tight">
                  {stats?.total_files ?? 0} files
                </p>
              </div>
              <div className="flex flex-col gap-2 rounded-xl p-6 bg-surface-card border border-border-subtle shadow-sm">
                <p className="text-text-secondary text-sm font-medium">PDF Reports</p>
                <p className="text-text-primary text-2xl font-bold tracking-tight">
                  {stats?.pdf_count ?? 0} files
                </p>
              </div>
              <div className="flex flex-col gap-2 rounded-xl p-6 bg-surface-card border border-border-subtle shadow-sm">
                <p className="text-text-secondary text-sm font-medium">Images & Traces</p>
                <p className="text-text-primary text-2xl font-bold tracking-tight">
                  {stats?.images_count ?? 0} files
                </p>
              </div>
            </>
          )}
        </div>
        <p className="text-[11px] text-text-muted px-1">{statsScopeText}</p>
      </div>

      {/* Source Tabs */}
      <div className="flex gap-2 overflow-x-auto pb-1">
        {SOURCE_TABS.map((tab) => {
          const count =
            tab.key === null
              ? stats?.total_files
              : stats?.by_source?.[tab.key];
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => {
                setSelectedSource(tab.id);
                setPage(1);
              }}
              className={`px-3.5 py-2 rounded-lg text-xs font-semibold transition-colors shrink-0 flex items-center gap-2 cursor-pointer ${
                selectedSource === tab.id
                  ? 'bg-primary text-on-primary shadow-xs'
                  : 'bg-surface-card hover:bg-canvas-lavender text-text-secondary border border-border-subtle'
              }`}
            >
              <span>{tab.label}</span>
              {typeof count === 'number' && (
                <span
                  className={`px-1.5 py-0.5 rounded-full text-[10px] font-bold ${
                    selectedSource === tab.id
                      ? 'bg-white/20 text-on-primary'
                      : 'bg-canvas-lavender text-text-secondary'
                  }`}
                >
                  {count}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {/* Search Input Bar */}
      <div className="relative w-full">
        <span className="material-symbols-outlined absolute left-4 top-3 text-[22px] text-text-muted">
          search
        </span>
        <input
          type="text"
          value={searchInput}
          onChange={(e) => setSearchInput(e.target.value)}
          placeholder="Search by file name, uploader, project, task or ticket key..."
          className="w-full h-12 pl-12 pr-10 bg-surface-card border border-border-subtle rounded-xl text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-btn-primary/20 shadow-sm text-sm"
        />
        {searchInput && (
          <button
            type="button"
            onClick={() => {
              setSearchInput('');
              setDebouncedSearch('');
              setPage(1);
            }}
            className="absolute right-3 top-3 text-text-muted hover:text-text-primary cursor-pointer"
            title="Clear search"
          >
            <span className="material-symbols-outlined text-[20px]">close</span>
          </button>
        )}
      </div>

      {/* File Type Filter Pills */}
      <div className="flex gap-2 overflow-x-auto pb-1">
        {TYPE_PILLS.map((pill) => (
          <button
            key={pill.id}
            type="button"
            onClick={() => {
              setSelectedType(pill.id);
              setPage(1);
            }}
            className={`px-4 py-1.5 rounded-lg text-sm font-medium transition-colors shrink-0 cursor-pointer ${
              selectedType === pill.id
                ? 'bg-btn-primary text-on-primary font-semibold'
                : 'bg-surface-card hover:bg-canvas-lavender text-text-secondary border border-border-subtle'
            }`}
          >
            {pill.label}
          </button>
        ))}
      </div>

      {/* Secondary Controls & Filtering Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 bg-surface-card p-3 rounded-xl border border-border-subtle shadow-sm">
        <div className="flex flex-wrap items-center gap-2.5">
          {/* Project Filter */}
          <div className="relative">
            <select
              aria-label="Filter by project"
              value={selectedProject}
              onChange={(e) => {
                setSelectedProject(e.target.value);
                setSelectedUploader('all');
                setPage(1);
              }}
              className="appearance-none bg-canvas-lavender hover:bg-surface-container border border-border-subtle text-text-primary text-xs font-medium rounded-lg pl-3 pr-8 py-2 focus:ring-1 focus:ring-primary focus:outline-none cursor-pointer"
            >
              <option value="all">All Projects</option>
              {projectList.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
            <span className="material-symbols-outlined pointer-events-none absolute right-2 top-2 text-text-secondary text-sm">
              expand_more
            </span>
          </div>

          {/* Uploader Filter */}
          <div className="relative">
            <select
              aria-label="Filter by uploader"
              value={selectedUploader}
              onChange={(e) => {
                setSelectedUploader(e.target.value);
                setPage(1);
              }}
              className="appearance-none bg-canvas-lavender hover:bg-surface-container border border-border-subtle text-text-primary text-xs font-medium rounded-lg pl-3 pr-8 py-2 focus:ring-1 focus:ring-primary focus:outline-none cursor-pointer"
            >
              <option value="all">All Uploaders</option>
              {availableUploaders.map((u) => (
                <option key={u.id} value={u.id}>
                  {u.full_name}
                </option>
              ))}
            </select>
            <span className="material-symbols-outlined pointer-events-none absolute right-2 top-2 text-text-secondary text-sm">
              expand_more
            </span>
          </div>

          {/* Sort Filter */}
          <div className="relative">
            <select
              aria-label="Sort files"
              value={sortBy}
              onChange={(e) => {
                setSortBy(e.target.value);
                setPage(1);
              }}
              className="appearance-none bg-canvas-lavender hover:bg-surface-container border border-border-subtle text-text-primary text-xs font-medium rounded-lg pl-3 pr-8 py-2 focus:ring-1 focus:ring-primary focus:outline-none cursor-pointer"
            >
              <option value="recent">Pinned & Recent</option>
              <option value="newest">Newest First</option>
              <option value="oldest">Oldest First</option>
              <option value="alpha">Alphabetical (A-Z)</option>
              <option value="name_desc">Alphabetical (Z-A)</option>
              <option value="size">File Size (Largest)</option>
            </select>
            <span className="material-symbols-outlined pointer-events-none absolute right-2 top-2 text-text-secondary text-sm">
              swap_vert
            </span>
          </div>
        </div>

        {/* View Toggle & Upload Action */}
        <div className="flex items-center gap-3">
          <div className="flex items-center bg-canvas-lavender p-0.5 rounded-lg border border-border-subtle">
            <button
              type="button"
              onClick={() => setViewMode('table')}
              className={`p-1.5 rounded-md flex items-center justify-center transition cursor-pointer ${
                viewMode === 'table' ? 'bg-surface-card text-primary shadow-xs' : 'text-text-secondary'
              }`}
              title="Table View"
            >
              <span className="material-symbols-outlined text-base">table_rows</span>
            </button>
            <button
              type="button"
              onClick={() => setViewMode('grid')}
              className={`p-1.5 rounded-md flex items-center justify-center transition cursor-pointer ${
                viewMode === 'grid' ? 'bg-surface-card text-primary shadow-xs' : 'text-text-secondary'
              }`}
              title="Grid View"
            >
              <span className="material-symbols-outlined text-base">grid_view</span>
            </button>
          </div>
          {canUpload && (
            <button
              onClick={() => setIsUploadModalOpen(true)}
              type="button"
              className="flex items-center gap-1.5 bg-btn-primary hover:bg-primary-hover text-on-primary px-3.5 py-1.5 rounded-lg text-xs font-semibold shadow-sm transition cursor-pointer"
            >
              <span className="material-symbols-outlined text-base">add</span>
              <span>Upload Document</span>
            </button>
          )}
        </div>
      </div>

      {/* Content Viewport */}
      {error ? (
        <div className="bg-surface-card rounded-xl border border-border-subtle p-8 shadow-sm">
          <ErrorState
            variant={error?.cause === 'network' ? 'network' : '500'}
            title="Unable to load files"
            description={
              error?.response?.status === 503
                ? 'The files service is currently undergoing maintenance. Please retry in a moment.'
                : error?.message || 'We encountered an unexpected error loading repository files.'
            }
            onRetry={handleRetry}
            isRetrying={isRetrying}
            actionText="Try Again"
          />
        </div>
      ) : loading ? (
        viewMode === 'table' ? (
          <div className="bg-surface-card rounded-xl border border-border-subtle shadow-sm overflow-hidden mb-8">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[740px] text-left border-collapse">
                <thead>
                  <tr className="border-b border-border-subtle bg-canvas-lavender/60 text-text-secondary text-xs uppercase tracking-wider font-semibold">
                    <th className="py-3 px-4">Document Name</th>
                    <th className="py-3 px-3">Source</th>
                    <th className="py-3 px-3">Size</th>
                    <th className="py-3 px-4">Uploaded By</th>
                    <th className="py-3 px-3">Uploaded Date</th>
                    <th className="py-3 px-3">Project & Origin</th>
                    <th className="py-3 px-4 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border-subtle text-xs">
                  {[1, 2, 3, 4, 5].map((row) => (
                    <tr key={row} className="animate-pulse">
                      <td className="py-3.5 px-4">
                        <div className="flex items-center gap-3">
                          <div className="size-8 rounded-lg bg-[#E8E6FE]/50 shrink-0" />
                          <div className="space-y-1.5 w-48">
                            <div className="h-3.5 bg-[#E8E6FE]/50 rounded w-3/4" />
                            <div className="h-2.5 bg-[#E8E6FE]/40 rounded w-1/2" />
                          </div>
                        </div>
                      </td>
                      <td className="py-3.5 px-3"><div className="h-4 bg-[#E8E6FE]/50 rounded w-20" /></td>
                      <td className="py-3.5 px-3"><div className="h-3 bg-[#E8E6FE]/50 rounded w-12" /></td>
                      <td className="py-3.5 px-4"><div className="h-3 bg-[#E8E6FE]/50 rounded w-24" /></td>
                      <td className="py-3.5 px-3"><div className="h-3 bg-[#E8E6FE]/50 rounded w-16" /></td>
                      <td className="py-3.5 px-3"><div className="h-3 bg-[#E8E6FE]/50 rounded w-24" /></td>
                      <td className="py-3.5 px-4 text-right"><div className="h-4 bg-[#E8E6FE]/50 rounded w-12 ml-auto" /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-4 mb-8">
            {[1, 2, 3, 4, 5, 6, 7, 8].map((card) => (
              <div key={card} className="bg-surface-card rounded-xl p-4 border border-border-subtle shadow-sm animate-pulse space-y-3">
                <div className="flex items-start justify-between">
                  <div className="size-10 rounded-lg bg-[#E8E6FE]/50" />
                  <div className="h-3 w-12 bg-[#E8E6FE]/50 rounded" />
                </div>
                <div className="space-y-1.5">
                  <div className="h-3.5 bg-[#E8E6FE]/50 rounded w-3/4" />
                  <div className="h-2.5 bg-[#E8E6FE]/40 rounded w-1/2" />
                </div>
              </div>
            ))}
          </div>
        )
      ) : files.length === 0 ? (
        (() => {
          const filesViewState = resolveCollectionViewState({
            loading,
            error,
            items: files,
            searchQuery: debouncedSearch,
            hasActiveFilters,
          });
          const isSearch = filesViewState === COLLECTION_STATES.EMPTY_SEARCH;
          const isFiltered = filesViewState === COLLECTION_STATES.EMPTY_FILTERED;
          return (
            <div className="my-6">
              <EmptyState
                variant={isSearch ? 'search' : isFiltered ? 'filtered' : 'default'}
                icon="folder_open"
                title={isSearch || isFiltered ? 'No matching documents' : 'No files yet'}
                description={
                  isSearch || isFiltered
                    ? 'No files matched your active filters or search term. Try adjusting your search query or reset your filters.'
                    : 'Your workspace currently has no files or attachments. Upload project specs or attach files within tasks, tickets, and discussions.'
                }
                canPerformAction={canUpload}
                action={{
                  label: 'Upload Document',
                  icon: 'cloud_upload',
                  onClick: () => setIsUploadModalOpen(true),
                }}
                secondaryAction={
                  isSearch || isFiltered
                    ? {
                        label: 'Reset Filters',
                        onClick: handleResetFilters,
                      }
                    : null
                }
              />
            </div>
          );
        })()
      ) : viewMode === 'table' ? (
        <div className="bg-surface-card rounded-xl border border-border-subtle shadow-sm overflow-hidden mb-8">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[780px] text-left border-collapse">
              <thead>
                <tr className="border-b border-border-subtle bg-canvas-lavender/60 text-text-secondary text-xs uppercase tracking-wider font-semibold">
                  <th className="py-3 px-4">Document Name</th>
                  <th className="py-3 px-3">Source</th>
                  <th className="py-3 px-3">Size</th>
                  <th className="py-3 px-4">Uploaded By</th>
                  <th className="py-3 px-3">Uploaded Date</th>
                  <th className="py-3 px-3">Project & Origin</th>
                  <th className="py-3 px-4 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border-subtle text-xs">
                {files.map((file) => {
                  const rowKey = file.uid || file.id;
                  const iconMeta = getFileIcon(file.file_type, file.name);
                  const uploader = file.uploader || { full_name: 'Team Member' };
                  const uploaderName = uploader.display_name || uploader.full_name || 'Team Member';
                  const projectName = file.project?.name || projectMap[file.project_id] || null;
                  const badgeStyle =
                    SOURCE_BADGE_STYLES[file.source_kind] ||
                    'bg-canvas-lavender text-text-secondary border-border-subtle';

                  return (
                    <tr
                      key={rowKey}
                      onClick={() => setSelectedFileForPreview(file)}
                      className="hover:bg-surface-container-low transition-colors group cursor-pointer"
                    >
                      <td className="py-3.5 px-4">
                        <div className="flex items-center gap-3">
                          <div className={`size-8 rounded-lg ${iconMeta.bg} flex items-center justify-center ${iconMeta.color} shrink-0`}>
                            <span className="material-symbols-outlined text-lg">{iconMeta.icon}</span>
                          </div>
                          <div className="truncate">
                            <p className="font-semibold text-text-primary text-sm group-hover:text-primary transition truncate max-w-xs flex items-center gap-1.5">
                              {file.is_pinned && (
                                <span className="material-symbols-outlined text-[14px] text-primary shrink-0" title="Pinned">
                                  push_pin
                                </span>
                              )}
                              <span className="truncate">{file.name}</span>
                            </p>
                            <p className="text-text-muted text-[11px] capitalize">
                              {file.file_type || 'Document'}
                            </p>
                          </div>
                        </div>
                      </td>
                      <td className="py-3.5 px-3 whitespace-nowrap">
                        <div className="flex flex-col gap-1">
                          <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-[10px] font-semibold border w-fit ${badgeStyle}`}>
                            {file.source_label || 'Project File'}
                          </span>
                          {file.is_internal && (
                            <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 text-[10px] font-bold w-fit">
                              <span className="material-symbols-outlined text-[10px]">lock</span>
                              Internal Note
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="py-3.5 px-3 font-medium text-text-secondary whitespace-nowrap">
                        {file.is_external_link && !file.size_bytes ? 'External' : formatBytes(file.size_bytes)}
                      </td>
                      <td className="py-3.5 px-4">
                        <div className="flex items-center gap-2">
                          <div className="size-6 rounded-full bg-primary-fixed text-primary font-bold text-[10px] flex items-center justify-center shrink-0">
                            {uploaderName.slice(0, 2).toUpperCase()}
                          </div>
                          <span className="font-medium text-text-primary truncate max-w-[140px]">{uploaderName}</span>
                        </div>
                      </td>
                      <td className="py-3.5 px-3 text-text-secondary whitespace-nowrap">
                        {file.created_at ? new Date(file.created_at).toLocaleDateString() : 'N/A'}
                      </td>
                      <td className="py-3.5 px-3 whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                        <div className="flex flex-col gap-0.5">
                          {file.project_id ? (
                            <Link
                              to={`/workspace/projects/${file.project_id}/files`}
                              className="font-medium text-text-primary hover:text-primary hover:underline truncate max-w-[180px]"
                            >
                              {projectName || file.project_id}
                            </Link>
                          ) : (
                            <span className="font-medium text-text-secondary">Workspace Task</span>
                          )}
                          {file.resource_type !== 'project' && file.resource_path ? (
                            <Link
                              to={file.resource_path}
                              className="inline-flex items-center gap-1 text-[10px] font-semibold text-primary bg-primary-fixed/60 hover:bg-primary-fixed px-1.5 py-0.5 rounded w-fit max-w-[200px] truncate"
                              title={file.resource_title || file.resource_ref || 'Open originating resource'}
                            >
                              <span className="truncate">
                                {file.resource_ref || file.resource_title || 'Open Resource'}
                              </span>
                              <span className="material-symbols-outlined text-[10px] shrink-0">open_in_new</span>
                            </Link>
                          ) : file.linked_task_number ? (
                            <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-status-open bg-blue-50 px-1.5 py-0.5 rounded w-fit">
                              <span className="material-symbols-outlined text-[10px]">confirmation_number</span>
                              #{file.linked_task_number}
                            </span>
                          ) : (
                            <span className="text-[10px] text-text-muted">Repository</span>
                          )}
                        </div>
                      </td>
                      <td className="py-3.5 px-4 text-right whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                        <div className="flex items-center justify-end gap-1">
                          <button
                            type="button"
                            onClick={() => setSelectedFileForPreview(file)}
                            className="p-1 text-text-secondary hover:text-primary hover:bg-canvas-lavender rounded cursor-pointer"
                            title="Preview File"
                          >
                            <span className="material-symbols-outlined text-base">visibility</span>
                          </button>
                          {file.is_external_link ? (
                            <a
                              href={file.file_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="p-1 text-text-secondary hover:text-primary hover:bg-canvas-lavender rounded cursor-pointer"
                              title="Open External Link"
                            >
                              <span className="material-symbols-outlined text-base">open_in_new</span>
                            </a>
                          ) : (
                            <button
                              type="button"
                              onClick={() => filesService.downloadLibraryFile(rowKey, file.name)}
                              className="p-1 text-text-secondary hover:text-primary hover:bg-canvas-lavender rounded cursor-pointer"
                              title="Download File"
                            >
                              <span className="material-symbols-outlined text-base">download</span>
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Pagination Footer */}
          <div className="px-4 py-3 bg-surface-card border-t border-border-subtle flex flex-wrap items-center justify-between gap-3 text-xs text-text-secondary">
            <span>
              Showing <strong>{startIndex}</strong>–<strong>{endIndex}</strong> of <strong>{total}</strong> matching files
            </span>
            <div className="flex items-center gap-3">
              <select
                aria-label="Files per page"
                value={pageSize}
                onChange={(e) => {
                  setPageSize(Number(e.target.value));
                  setPage(1);
                }}
                className="bg-canvas-lavender border border-border-subtle rounded-md px-2 py-1 text-xs text-text-primary cursor-pointer"
              >
                <option value={25}>25 / page</option>
                <option value={50}>50 / page</option>
              </select>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="px-2.5 py-1 rounded-md border border-border-subtle bg-surface-card hover:bg-canvas-lavender disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
                >
                  Previous
                </button>
                <span className="px-2 font-medium text-text-primary">
                  Page {page} of {totalPages}
                </span>
                <button
                  type="button"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                  className="px-2.5 py-1 rounded-md border border-border-subtle bg-surface-card hover:bg-canvas-lavender disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
                >
                  Next
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : (
        /* Grid View */
        <div className="space-y-4 mb-8">
          <div className="grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-4">
            {files.map((file) => {
              const rowKey = file.uid || file.id;
              const iconMeta = getFileIcon(file.file_type, file.name);
              const badgeStyle =
                SOURCE_BADGE_STYLES[file.source_kind] ||
                'bg-canvas-lavender text-text-secondary border-border-subtle';
              return (
                <div
                  key={rowKey}
                  onClick={() => setSelectedFileForPreview(file)}
                  className="bg-surface-card rounded-xl p-4 border border-border-subtle shadow-sm hover:shadow-md transition cursor-pointer flex flex-col justify-between gap-3"
                >
                  <div className="flex items-start justify-between">
                    <div className={`size-10 rounded-lg ${iconMeta.bg} flex items-center justify-center ${iconMeta.color}`}>
                      <span className="material-symbols-outlined text-xl">{iconMeta.icon}</span>
                    </div>
                    <span className="text-[11px] text-text-muted">
                      {file.is_external_link && !file.size_bytes ? 'Link' : formatBytes(file.size_bytes)}
                    </span>
                  </div>
                  <div className="space-y-1.5">
                    <h4 className="font-semibold text-text-primary text-sm truncate" title={file.name}>
                      {file.name}
                    </h4>
                    <div className="flex flex-wrap items-center gap-1">
                      <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${badgeStyle}`}>
                        {file.source_label || 'Project File'}
                      </span>
                      {file.resource_ref && (
                        <Link
                          to={file.resource_path}
                          onClick={(e) => e.stopPropagation()}
                          className="text-[10px] font-semibold text-primary hover:underline truncate max-w-[120px]"
                        >
                          {file.resource_ref}
                        </Link>
                      )}
                    </div>
                    <p className="text-[11px] text-text-muted">
                      {file.created_at ? new Date(file.created_at).toLocaleDateString() : 'N/A'}
                    </p>
                  </div>
                </div>
              );
            })}
          </div>
          <div className="px-4 py-3 bg-surface-card rounded-xl border border-border-subtle flex flex-wrap items-center justify-between gap-3 text-xs text-text-secondary">
            <span>
              Showing <strong>{startIndex}</strong>–<strong>{endIndex}</strong> of <strong>{total}</strong> matching files
            </span>
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                disabled={page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="px-2.5 py-1 rounded-md border border-border-subtle bg-surface-card hover:bg-canvas-lavender disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
              >
                Previous
              </button>
              <span className="px-2 font-medium text-text-primary">
                Page {page} of {totalPages}
              </span>
              <button
                type="button"
                disabled={page >= totalPages}
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                className="px-2.5 py-1 rounded-md border border-border-subtle bg-surface-card hover:bg-canvas-lavender disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
              >
                Next
              </button>
            </div>
          </div>
        </div>
      )}

      {/* File Upload Modal */}
      <FileUploadModal
        isOpen={isUploadModalOpen}
        onClose={() => setIsUploadModalOpen(false)}
        onFileUploaded={handleFileUploaded}
        projects={projectList}
      />

      {/* File Preview Drawer */}
      <FilePreviewDrawer
        file={selectedFileForPreview}
        project={
          selectedFileForPreview?.project ||
          projectList.find((p) => p.id === selectedFileForPreview?.project_id) ||
          null
        }
        isOpen={Boolean(selectedFileForPreview)}
        onClose={() => setSelectedFileForPreview(null)}
        onFileDeleted={handleFileDeleted}
      />
    </div>
  );
};

export default CentralFilesPage;
