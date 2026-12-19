import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import esbuild from '../../../node_modules/esbuild/lib/main.js';

function createFakeElement(tagName) {
  const listeners = new Map();
  const children = [];
  return {
    nodeType: 1,
    tagName: String(tagName).toUpperCase(),
    get ownerDocument() {
      return globalThis.document;
    },
    children,
    childNodes: children,
    get textContent() {
      return children.map(collectText).join('');
    },
    set textContent(v) {
      children.length = 0;
      if (v !== null && v !== undefined && String(v) !== '') {
        const txt = globalThis.document.createTextNode(String(v));
        txt.parentNode = this;
        children.push(txt);
      }
    },
    get options() {
      return children.filter((c) => c.tagName === 'OPTION');
    },
    selected: false,
    defaultSelected: false,
    parentNode: null,
    style: {},
    dataset: {},
    className: '',
    value: '',
    checked: false,
    disabled: false,
    attributes: new Map(),
    setAttribute(k, v) {
      this.attributes.set(k, String(v));
    },
    removeAttribute(k) {
      this.attributes.delete(k);
    },
    getAttribute(k) {
      return this.attributes.get(k) ?? null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(ev) {
      for (const fn of [...(listeners.get(ev.type) || [])]) fn(ev);
      return true;
    },
    appendChild(child) {
      child.parentNode = this;
      children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      child.parentNode = this;
      const idx = ref ? children.indexOf(ref) : -1;
      if (idx === -1) children.push(child);
      else children.splice(idx, 0, child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx !== -1) children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    querySelector() {
      return null;
    },
    focus() {},
    contains(target) {
      return target === this || children.some((c) => c.contains?.(target));
    },
  };
}

const fakeBody = createFakeElement('body');
const fakeDocElem = createFakeElement('html');

const RealBroadcastChannel = globalThis.BroadcastChannel;
const openedChannels = [];
if (RealBroadcastChannel) {
  globalThis.BroadcastChannel = class TrackedBroadcastChannel extends RealBroadcastChannel {
    constructor(name) {
      super(name);
      this.unref?.();
      openedChannels.push(this);
    }
  };
}
test.after(() => {
  while (openedChannels.length > 0) {
    try {
      openedChannels.pop().close();
    } catch {}
  }
});

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
if (!globalThis.window) globalThis.window = globalThis;
globalThis.window.location = { origin: 'http://localhost:5173', protocol: 'http:', hostname: 'localhost', host: 'localhost:5173', href: 'http://localhost:5173/workspace/files', pathname: '/workspace/files', search: '' };
globalThis.window.history = { replaceState() {}, pushState() {} };
globalThis.window.HTMLIFrameElement = class HTMLIFrameElement {};
globalThis.window.HTMLElement = class HTMLElement {};
globalThis.window.HTMLInputElement = class HTMLInputElement {};
globalThis.window.HTMLTextAreaElement = class HTMLTextAreaElement {};
globalThis.window.HTMLSelectElement = class HTMLSelectElement {};
globalThis.window.Node = class Node {};
globalThis.window.addEventListener = () => {};
globalThis.window.removeEventListener = () => {};
globalThis.window.URL = globalThis.URL || {};
globalThis.window.URL.createObjectURL = () => 'blob:http://localhost/fake';
globalThis.window.URL.revokeObjectURL = () => {};

const clipboardCopies = [];
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  value: {
    userAgent: 'Mozilla/5.0 NodeTest',
    clipboard: {
      writeText(val) {
        clipboardCopies.push(val);
        return Promise.resolve();
      },
    },
  },
});

globalThis.document = {
  nodeType: 9,
  cookie: '',
  body: fakeBody,
  documentElement: fakeDocElem,
  activeElement: fakeBody,
  createElement(tag) {
    return createFakeElement(tag);
  },
  createElementNS(_ns, tag) {
    return createFakeElement(tag);
  },
  createTextNode(text) {
    return { nodeType: 3, textContent: String(text), parentNode: null };
  },
  createComment(text) {
    return { nodeType: 8, textContent: String(text), parentNode: null };
  },
  addEventListener() {},
  removeEventListener() {},
  querySelector() {
    return null;
  },
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      context.parentURL?.startsWith('file:') &&
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !path.extname(specifier)
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      for (const ext of ['.jsx', '.js']) {
        const candidate = path.resolve(parentDir, `${specifier}${ext}`);
        if (fs.existsSync(candidate)) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith('file:') && url.includes('/frontend/src/') && (url.endsWith('.jsx') || url.endsWith('.js'))) {
      const filePath = fileURLToPath(url);
      const raw = fs
        .readFileSync(filePath, 'utf8')
        .replaceAll('import.meta.env', '({ VITE_API_BASE_URL: "http://localhost:8000/api/v1", MODE: "test", DEV: false, PROD: true })');
      if (url.endsWith('.jsx')) {
        const transformed = esbuild.transformSync(raw, {
          loader: 'jsx',
          format: 'esm',
          jsx: 'automatic',
          sourcefile: filePath,
        });
        return { format: 'module', source: transformed.code, shortCircuit: true };
      }
      return { format: 'module', source: raw, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const React = (await import('react')).default;
const { createRoot } = await import('react-dom/client');
const { MemoryRouter } = await import('react-router-dom');
const { apiClient, authService } = await import('../../services/api.js');
const { filesService } = await import('../../services/filesService.js');
const { CentralFilesPage } = await import('./pages/CentralFilesPage.jsx');
const { FilePreviewDrawer } = await import('./components/FilePreviewDrawer.jsx');

function collectText(node) {
  if (!node) return '';
  if (node.nodeType === 3) return node.textContent || '';
  return (node.children || []).map(collectText).join(' ');
}

function findAllDomNodes(node, pred, acc = []) {
  if (!node || node.nodeType !== 1) return acc;
  if (pred(node)) acc.push(node);
  for (const ch of node.children || []) findAllDomNodes(ch, pred, acc);
  return acc;
}

function getReactProps(domNode) {
  const key = Object.keys(domNode).find((k) => k.startsWith('__reactProps$'));
  return key ? domNode[key] : {};
}

const flush = async (ms = 30) => {
  await React.act(async () => {
    await new Promise((r) => setTimeout(r, ms));
    await Promise.resolve();
    await Promise.resolve();
  });
};

test('ENH-003 CentralFilesPage renders unified sources, debounces search, paginates, and navigates to resource origins', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  const libraryCalls = [];
  const statsCalls = [];
  authService.setCurrentUserCache({ id: 'u_1', organization_id: 'org_1', role: 'owner' });

  const sampleItems = [
    {
      id: 'project_file:pf_1',
      uid: 'project_file:pf_1',
      raw_id: 'pf_1',
      source_kind: 'project_file',
      source_group: 'project_file',
      source_label: 'Project File',
      name: 'architecture.pdf',
      file_type: 'document',
      size_bytes: 2048,
      is_pinned: true,
      is_external_link: false,
      file_url: '/api/v1/files/library/project_file:pf_1/download',
      preview_supported: true,
      can_delete: true,
      is_internal: false,
      created_at: '2026-12-19T10:00:00Z',
      project_id: 'proj_1',
      project: { id: 'proj_1', name: 'Core Platform', key: 'CORE' },
      uploader_id: 'u_1',
      uploader: { id: 'u_1', full_name: 'Alice Lead', email: 'alice@acme.io' },
      resource_type: 'project',
      resource_id: 'proj_1',
      resource_ref: 'CORE',
      resource_title: 'Core Platform',
      resource_path: '/workspace/projects/proj_1/files',
      linked_task_number: 'TASK-101',
    },
    {
      id: 'ticket_handoff:att_h',
      uid: 'ticket_handoff:att_h',
      raw_id: 'att_h',
      source_kind: 'ticket_handoff',
      source_group: 'ticket',
      source_label: 'Ticket Handoff',
      name: 'handoff-trace.log',
      file_type: 'media',
      size_bytes: 1024,
      is_pinned: false,
      is_external_link: false,
      file_url: '/api/v1/files/library/ticket_handoff:att_h/download',
      preview_supported: true,
      can_delete: false,
      is_internal: false,
      created_at: '2026-12-19T09:00:00Z',
      project_id: 'proj_1',
      project: { id: 'proj_1', name: 'Core Platform', key: 'CORE' },
      uploader_id: 'u_2',
      uploader: { id: 'u_2', full_name: 'Bob Responder', email: 'bob@acme.io' },
      resource_type: 'ticket',
      resource_id: 'tkt_9',
      resource_ref: 'TCK-901',
      resource_title: 'Gateway 502',
      resource_path: '/workspace/tickets/tkt_9',
      linked_task_number: 'TCK-901',
    },
    {
      id: 'discussion_reply:att_d',
      uid: 'discussion_reply:att_d',
      raw_id: 'att_d',
      source_kind: 'discussion_reply',
      source_group: 'discussion',
      source_label: 'Discussion Reply',
      name: 'capacity-notes.csv',
      file_type: 'document',
      size_bytes: 512,
      is_pinned: false,
      is_external_link: false,
      file_url: '/api/v1/files/library/discussion_reply:att_d/download',
      preview_supported: true,
      can_delete: true,
      is_internal: false,
      created_at: '2026-12-19T08:00:00Z',
      project_id: 'proj_1',
      project: { id: 'proj_1', name: 'Core Platform', key: 'CORE' },
      uploader_id: 'u_1',
      uploader: { id: 'u_1', full_name: 'Alice Lead', email: 'alice@acme.io' },
      resource_type: 'discussion',
      resource_id: 'disc_3',
      resource_ref: 'CORE',
      resource_title: 'Q4 Capacity',
      resource_path: '/workspace/discussions/disc_3',
    },
  ];

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/projects')) {
      return { status: 200, data: [{ id: 'proj_1', name: 'Core Platform', key: 'CORE', visibility: 'organization' }], headers: {}, config };
    }
    if (url.includes('/files/stats')) {
      statsCalls.push(config.params || {});
      return { status: 200, data: {}, headers: {}, config };
    }
    if (url.includes('/files/library')) {
      libraryCalls.push({ ...(config.params || {}) });
      const src = config.params?.source;
      const filtered = src ? sampleItems.filter((i) => i.source_group === src) : sampleItems;
      return {
        status: 200,
        data: {
          items: filtered,
          total: filtered.length,
          page: config.params?.page || 1,
          page_size: config.params?.page_size || 25,
          total_pages: 2,
          stats: {
            total_files: 3,
            total_bytes: 3584,
            total_storage_formatted: '3.5 KB',
            pdf_count: 1,
            images_count: 0,
            external_link_count: 0,
            by_source: { project_file: 1, task: 0, ticket: 1, discussion: 1 },
            stats_scope: config.params?.project_id ? 'project' : 'organization',
          },
          available_uploaders: [
            { id: 'u_1', full_name: 'Alice Lead', email: 'alice@acme.io' },
            { id: 'u_2', full_name: 'Bob Responder', email: 'bob@acme.io' },
          ],
        },
        headers: {},
        config,
      };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(MemoryRouter, { initialEntries: ['/workspace/files'] }, React.createElement(CentralFilesPage))
      );
    });
    await flush(50);

    // No redundant /files/stats call; 1 unified /files/library call
    assert.equal(statsCalls.length, 0);
    assert.equal(libraryCalls.length, 1);

    // Inert table checkboxes removed
    const checkboxes = findAllDomNodes(container, (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox');
    assert.equal(checkboxes.length, 0);

    const txt = collectText(container);
    assert.match(txt, /Project File/);
    assert.match(txt, /Ticket Handoff/);
    assert.match(txt, /Discussion Reply/);
    assert.match(txt, /TCK-901/);

    // Links to resource origins exist
    const links = findAllDomNodes(container, (el) => el.tagName === 'A').map((a) => a.getAttribute('href'));
    assert.ok(links.includes('/workspace/tickets/tkt_9'));
    assert.ok(links.includes('/workspace/discussions/disc_3'));
    assert.ok(links.includes('/workspace/projects/proj_1/files'));

    // Debounced search: rapid changes do not fire until ~350ms
    const searchInput = findAllDomNodes(container, (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'text')[0];
    await React.act(async () => {
      getReactProps(searchInput).onChange({ target: { value: 'T' } });
      getReactProps(searchInput).onChange({ target: { value: 'TCK' } });
      getReactProps(searchInput).onChange({ target: { value: 'TCK-901' } });
    });
    assert.equal(libraryCalls.length, 1);
    await flush(420);
    assert.equal(libraryCalls.length, 2);
    assert.equal(libraryCalls[1].search, 'TCK-901');

    // Source tab filter
    const ticketsBtn = findAllDomNodes(container, (el) => el.tagName === 'BUTTON' && collectText(el).includes('Tickets'))[0];
    await React.act(async () => {
      getReactProps(ticketsBtn).onClick();
    });
    await flush(40);
    assert.equal(libraryCalls.at(-1).source, 'ticket');

    // Concurrent identical library GETs deduplicate when signal is not supplied
    let hits = 0;
    apiClient.defaults.adapter = async (config) => {
      hits += 1;
      await new Promise((r) => setTimeout(r, 20));
      return { status: 200, data: { items: [], total: 0, page: 1, page_size: 25, total_pages: 1, stats: {}, available_uploaders: [] }, headers: {}, config };
    };
    await Promise.all([
      filesService.listLibraryFiles({ page: 1, page_size: 25 }),
      filesService.listLibraryFiles({ page: 1, page_size: 25 }),
    ]);
    assert.equal(hits, 1);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    authService.setCurrentUserCache(null);
  }
});

test('ENH-003 FilePreviewDrawer copies resource link and routes library preview/delete cleanly', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  clipboardCopies.length = 0;
  const requests = [];

  apiClient.defaults.adapter = async (config) => {
    requests.push({ method: config.method, url: config.url });
    if (config.url.includes('/preview')) {
      return { status: 200, data: 'hello trace log', headers: {}, config };
    }
    if (config.method === 'delete') {
      return { status: 200, data: { success: true, id: 'ticket_comment:att_c1' }, headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const deletedIds = [];
  const fileObj = {
    id: 'ticket_comment:att_c1',
    uid: 'ticket_comment:att_c1',
    source_kind: 'ticket_comment',
    source_label: 'Ticket Comment',
    name: 'trace.log',
    file_type: 'media',
    size_bytes: 120,
    can_delete: true,
    is_internal: true,
    project_id: 'proj_1',
    project: { id: 'proj_1', name: 'Core Platform', key: 'CORE' },
    resource_type: 'ticket',
    resource_id: 'tkt_42',
    resource_ref: 'TCK-42',
    resource_title: 'API Timeout',
    resource_path: '/workspace/tickets/tkt_42',
    uploader: { id: 'u_1', full_name: 'Alice Lead', email: 'alice@acme.io' },
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          MemoryRouter,
          null,
          React.createElement(FilePreviewDrawer, {
            file: fileObj,
            isOpen: true,
            onClose() {},
            onFileDeleted(uid) {
              deletedIds.push(uid);
            },
          })
        )
      );
    });
    await flush(50);

    assert.ok(requests.some((r) => r.url.includes('/files/library/ticket_comment%3Aatt_c1/preview')));
    const txt = collectText(container);
    assert.match(txt, /Internal/);
    assert.match(txt, /Ticket Comment/);
    assert.match(txt, /TCK-42/);
    assert.match(txt, /hello trace log/);

    const copyBtn = findAllDomNodes(container, (el) => el.tagName === 'BUTTON' && collectText(el).includes('Copy Link'))[0];
    await React.act(async () => {
      getReactProps(copyBtn).onClick();
    });
    assert.equal(clipboardCopies[0], 'http://localhost:5173/workspace/tickets/tkt_42');
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});
