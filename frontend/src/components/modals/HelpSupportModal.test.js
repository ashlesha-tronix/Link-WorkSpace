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
    querySelectorAll() {
      return [];
    },
    focus() {},
    contains(target) {
      return target === this || children.some((c) => c.contains?.(target));
    },
  };
}

function collectText(node) {
  if (!node) return '';
  if (node.nodeType === 3) return node.nodeValue ?? node.textContent ?? '';
  return (node.childNodes || []).map(collectText).join(' ');
}

function getReactProps(domNode) {
  if (!domNode || typeof domNode !== 'object') return null;
  const key = Object.keys(domNode).find((k) => k.startsWith('__reactProps$'));
  return key ? domNode[key] : null;
}

function findDomNode(root, predicate) {
  if (!root) return null;
  if (predicate(root)) return root;
  for (const child of root.childNodes || []) {
    const match = findDomNode(child, predicate);
    if (match) return match;
  }
  return null;
}

const windowListeners = new Map();
const fakeBody = createFakeElement('body');
const fakeDocElem = createFakeElement('html');
fakeDocElem.appendChild(fakeBody);

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.CustomEvent = class CustomEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.detail = init.detail;
  }
};
globalThis.window = {
  location: { origin: 'http://localhost:3000', href: 'http://localhost:3000/', protocol: 'http:', hostname: 'localhost', host: 'localhost:3000' },
  HTMLIFrameElement: class HTMLIFrameElement {},
  HTMLElement: class HTMLElement {},
  HTMLInputElement: class HTMLInputElement {},
  HTMLTextAreaElement: class HTMLTextAreaElement {},
  HTMLSelectElement: class HTMLSelectElement {},
  Node: class Node {},
  addEventListener(type, fn) {
    if (!windowListeners.has(type)) windowListeners.set(type, new Set());
    windowListeners.get(type).add(fn);
  },
  removeEventListener(type, fn) {
    windowListeners.get(type)?.delete(fn);
  },
  dispatchEvent(ev) {
    for (const fn of [...(windowListeners.get(ev.type) || [])]) fn(ev);
    return true;
  },
};
globalThis.document = {
  nodeType: 9,
  cookie: '',
  body: fakeBody,
  documentElement: fakeDocElem,
  activeElement: fakeBody,
  createElement: (tag) => createFakeElement(tag),
  createElementNS: (_ns, tag) => createFakeElement(tag),
  createTextNode: (text) => ({
    nodeType: 3,
    nodeValue: String(text),
    get textContent() {
      return this.nodeValue;
    },
    set textContent(v) {
      this.nodeValue = String(v);
    },
    parentNode: null,
  }),
  createComment: (text) => ({ nodeType: 8, textContent: String(text), parentNode: null }),
  addEventListener() {},
  removeEventListener() {},
  getElementById: (id) => findDomNode(fakeBody, (n) => getReactProps(n)?.id === id || n.getAttribute?.('id') === id),
};
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };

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

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (
      context.parentURL?.startsWith('file:') &&
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      !path.extname(specifier)
    ) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL));
      for (const candidateRel of [`${specifier}.jsx`, `${specifier}.js`, `${specifier}/index.jsx`, `${specifier}/index.js`]) {
        const candidate = path.resolve(parentDir, candidateRel);
        if (fs.existsSync(candidate)) {
          return { url: pathToFileURL(candidate).href, shortCircuit: true };
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith('/package.json')) {
      const filePath = fileURLToPath(url);
      const jsonText = fs.readFileSync(filePath, 'utf8');
      return { format: 'module', source: `export default ${jsonText};`, shortCircuit: true };
    }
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
const { apiClient } = await import('../../services/api.js');
const { HelpSupportModal } = await import('./HelpSupportModal.jsx');
const { WorkspaceSettingsSection } = await import('../../modules/settings/components/WorkspaceSettingsSection.jsx');
const { validateWorkspaceSettingsForm } = await import('../../modules/settings/utils/workspaceSettingsValidation.js');

const flushMicrotasks = async (ms = 25) => {
  await React.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    await Promise.resolve();
    await Promise.resolve();
  });
};

test('BUG-006 HelpSupportModal supports Technical vs Organization routing, unconfigured states, validation, and form reset', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  globalThis.document.cookie = 'lw_csrf_token=test_csrf_token';

  const postPayloads = [];
  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    const method = (config.method || 'get').toLowerCase();
    if (method === 'get' && url === '/support/config') {
      return {
        status: 200,
        data: {
          technical_support_available: true,
          organization_support_available: false,
          brevo_configured: true,
          organization_name: 'Alpha Org',
        },
        headers: {},
        config,
      };
    }
    if (method === 'post' && url === '/support/requests') {
      postPayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      return {
        status: 201,
        data: {
          id: 'req-uuid-1234',
          reference_code: 'SUP-TEST123456',
          support_type: 'technical',
          recipient_delivery_state: 'provider_accepted',
          requester_delivery_state: 'failed',
        },
        headers: {},
        config,
      };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);

  try {
    await React.act(async () => {
      root.render(
        React.createElement(HelpSupportModal, {
          isOpen: true,
          onClose: () => {},
          onOpenShortcuts: () => {},
        })
      );
    });
    await flushMicrotasks();

    // Preserves Keyboard Shortcuts
    assert.ok(collectText(fakeBody).includes('Keyboard Shortcuts'));

    // Switching to Organization Support shows workspace administrator contact prompt
    const orgBtn = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-type-organization');
    assert.ok(orgBtn);
    await React.act(async () => {
      getReactProps(orgBtn).onClick();
    });
    await flushMicrotasks();
    assert.ok(
      collectText(fakeBody).includes('contact your workspace administrator'),
      'Expected unconfigured organization support guidance'
    );

    // Switch back to Technical Support and test submission + reference + honest delivery status + reset
    const techBtn = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-type-technical');
    await React.act(async () => {
      getReactProps(techBtn).onClick();
    });

    const subjectInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-subject');
    const categorySelect = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-category');
    const messageInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-message');
    const formEl = findDomNode(fakeBody, (n) => n.tagName === 'FORM');

    await React.act(async () => {
      getReactProps(subjectInput).onChange({ target: { value: 'Login loop issue' } });
      getReactProps(categorySelect).onChange({ target: { value: 'login' } });
      getReactProps(messageInput).onChange({ target: { value: 'Redirects back to login' } });
    });

    await React.act(async () => {
      getReactProps(formEl).onSubmit({ preventDefault: () => {} });
    });
    await flushMicrotasks();

    assert.equal(postPayloads.length, 1);
    assert.equal(postPayloads[0].support_type, 'technical');
    assert.equal(postPayloads[0].category, 'login');

    const textAfter = collectText(fakeBody);
    assert.ok(textAfter.includes('SUP-TEST123456'), 'Expected unique support reference displayed');
    assert.ok(textAfter.includes('Email accepted by delivery provider'), 'Expected honest provider acceptance message');
    assert.ok(textAfter.includes('queued for automatic retry'), 'Expected failed requester email notice');

    // Form fields reset after successful submission
    assert.equal(getReactProps(findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-subject')).value, '');
    assert.equal(getReactProps(findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'support-message')).value, '');
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    fakeBody.children.length = 0;
  }
});

test('BUG-006 WorkspaceSettings validation and Organization Support Email owner-only RBAC', async () => {
  assert.equal(
    validateWorkspaceSettingsForm({
      name: 'Alpha',
      slug: 'alpha',
      timezone: 'UTC',
      working_schedule: '24x7',
      support_email: 'bad-email',
    }).isValid,
    false
  );
  assert.equal(
    validateWorkspaceSettingsForm({
      name: 'Alpha',
      slug: 'alpha',
      timezone: 'UTC',
      working_schedule: '24x7',
      support_email: 'org.support@example.com',
    }).isValid,
    true
  );

  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);
  const baseProps = {
    isActive: true,
    settingsData: { organization_id: 'org_1', name: 'Alpha', slug: 'alpha' },
    form: {
      name: 'Alpha',
      slug: 'alpha',
      industry: 'technology',
      industry_other: '',
      size_range: '1-10',
      timezone: 'UTC',
      working_schedule: '24x7 Continuous Tier-1 Operations',
      support_email: 'org.support@example.com',
    },
    onFormChange: () => {},
    isDirty: false,
    canEdit: true,
    loading: false,
    loadError: null,
    saving: false,
    saveError: null,
    logoUploading: false,
    onRetryLoad: () => {},
    onSave: () => {},
    onDiscard: () => {},
    onUploadLogo: () => {},
    onDeleteLogo: () => {},
  };

  try {
    // Non-owner Admin cannot edit Organization Support Email
    await React.act(async () => {
      root.render(React.createElement(WorkspaceSettingsSection, { ...baseProps, canEditSupportEmail: false }));
    });
    const adminInput = findDomNode(container, (n) => getReactProps(n)?.id === 'workspace-support-email');
    assert.ok(adminInput);
    assert.equal(getReactProps(adminInput).disabled, true);

    // Owner can edit Organization Support Email
    await React.act(async () => {
      root.render(React.createElement(WorkspaceSettingsSection, { ...baseProps, canEditSupportEmail: true }));
    });
    const ownerInput = findDomNode(container, (n) => getReactProps(n)?.id === 'workspace-support-email');
    assert.equal(getReactProps(ownerInput).disabled, false);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    fakeBody.children.length = 0;
  }
});
