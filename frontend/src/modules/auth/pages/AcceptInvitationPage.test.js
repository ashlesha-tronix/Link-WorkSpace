import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { registerHooks } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import esbuild from '../../../../node_modules/esbuild/lib/main.js';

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
    parentNode: null,
    style: {},
    dataset: {},
    className: '',
    value: '',
    checked: false,
    get disabled() {
      return this.attributes.has('disabled');
    },
    set disabled(v) {
      if (v) this.attributes.set('disabled', '');
      else this.attributes.delete('disabled');
    },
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
  };
}

function collectText(node) {
  if (!node) return '';
  if (node.nodeType === 3) return node.nodeValue ?? node.textContent ?? '';
  return (node.childNodes || []).map(collectText).join(' ');
}

const windowListeners = new Map();
const dispatchedEvents = [];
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
  location: {
    origin: 'http://localhost:5173',
    protocol: 'http:',
    hostname: 'localhost',
    host: 'localhost:5173',
  },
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
    dispatchedEvents.push(ev);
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
const { MemoryRouter, Routes, Route } = await import('react-router-dom');
const { AuthContext } = await import('../../../context/AuthContext.jsx');
const { ToastProvider } = await import('../../../context/ToastContext.jsx');
const { apiClient, authService } = await import('../../../services/api.js');
const { AcceptInvitationPage } = await import('./AcceptInvitationPage.jsx');

const flush = async (ms = 25) => {
  await React.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    await Promise.resolve();
    await Promise.resolve();
  });
};

test('BUG-011 AcceptInvitationPage refreshes auth context immediately with email_verified=true for email invitations', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  globalThis.document.cookie = 'lw_csrf_token=csrf_test';
  dispatchedEvents.length = 0;

  let refreshedForceCount = 0;
  let currentContextUser = {
    id: 'usr_1',
    email: 'invitee@acme.io',
    email_verified: false,
    onboarding_completed: true,
    organization_required: true,
  };

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/users/invitations/accept')) {
      return {
        status: 200,
        data: {
          success: true,
          organization_id: 'org_main',
          role: 'member',
          email_verified: true,
          email_verified_by_invitation: true,
          message: 'Invitation accepted. Workspace membership is now active.',
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/auth/csrf')) {
      return { status: 200, data: { csrf_token: 'csrf_1' }, headers: {}, config };
    }
    throw new Error(`Unexpected API call: ${url}`);
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          {
            value: {
              isLoading: false,
              isAuthenticated: true,
              user: currentContextUser,
              refreshUser: async (opts) => {
                if (opts?.force) refreshedForceCount += 1;
                currentContextUser = {
                  ...currentContextUser,
                  organization_id: 'org_main',
                  organization_required: false,
                  email_verified: true,
                };
                return currentContextUser;
              },
            },
          },
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/auth/accept-invitation?token=email-tok-1'] },
              React.createElement(
                Routes,
                null,
                React.createElement(Route, {
                  path: '/auth/accept-invitation',
                  element: React.createElement(AcceptInvitationPage),
                }),
                React.createElement(Route, {
                  path: '/workspace/dashboard',
                  element: React.createElement('div', null, 'Dashboard'),
                })
              )
            )
          )
        )
      );
    });
    await flush();

    assert.equal(refreshedForceCount, 1);
    assert.equal(currentContextUser.email_verified, true);
    assert.equal(authService.getCurrentUserSync().email_verified, true);
    const updatedEv = dispatchedEvents.find((ev) => ev.type === 'auth-user-updated');
    assert.ok(updatedEv);
    assert.equal(updatedEv.detail.email_verified, true);
    assert.match(collectText(container), /your email address has been verified/i);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});

test('BUG-011 AcceptInvitationPage does not claim email verified when invitation was manual link', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  globalThis.document.cookie = 'lw_csrf_token=csrf_test';

  let currentContextUser = {
    id: 'usr_2',
    email: 'manual@acme.io',
    email_verified: false,
    onboarding_completed: true,
    organization_required: true,
  };

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/users/invitations/accept')) {
      return {
        status: 200,
        data: {
          success: true,
          organization_id: 'org_main',
          role: 'member',
          email_verified: false,
          email_verified_by_invitation: false,
          message: 'Invitation accepted. Workspace membership is now active.',
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/auth/csrf')) {
      return { status: 200, data: { csrf_token: 'csrf_2' }, headers: {}, config };
    }
    throw new Error(`Unexpected API call: ${url}`);
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          {
            value: {
              isLoading: false,
              isAuthenticated: true,
              user: currentContextUser,
              refreshUser: async () => {
                currentContextUser = {
                  ...currentContextUser,
                  organization_id: 'org_main',
                  organization_required: false,
                  email_verified: false,
                };
                return currentContextUser;
              },
            },
          },
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/auth/accept-invitation?token=manual-tok-2'] },
              React.createElement(
                Routes,
                null,
                React.createElement(Route, {
                  path: '/auth/accept-invitation',
                  element: React.createElement(AcceptInvitationPage),
                }),
                React.createElement(Route, {
                  path: '/workspace/dashboard',
                  element: React.createElement('div', null, 'Dashboard'),
                })
              )
            )
          )
        )
      );
    });
    await flush();

    assert.equal(currentContextUser.email_verified, false);
    const rendered = collectText(container);
    assert.match(rendered, /Invitation Accepted/i);
    assert.doesNotMatch(rendered, /your email address has been verified/i);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});
