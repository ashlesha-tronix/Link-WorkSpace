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

function findAllDomNodes(root, predicate, out = []) {
  if (!root) return out;
  if (predicate(root)) out.push(root);
  for (const child of root.childNodes || []) {
    findAllDomNodes(child, predicate, out);
  }
  return out;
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
  location: {
    origin: 'http://localhost:5173',
    protocol: 'http:',
    hostname: 'localhost',
    host: 'localhost:5173',
    assign() {},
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
    for (const fn of [...(windowListeners.get(ev.type) || [])]) fn(ev);
    return true;
  },
};
globalThis.document = {
  nodeType: 9,
  cookie: 'lw_csrf_token=csrf_enh002',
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
const { AuthContext } = await import('../../context/AuthContext.jsx');
const { ToastProvider } = await import('../../context/ToastContext.jsx');
const { apiClient, authService } = await import('../../services/api.js');
const { LegalPolicyPage, LegalAcceptancePage } = await import('./index.js');
const { AcceptInvitationPage } = await import('../auth/pages/AcceptInvitationPage.jsx');
const { RegisterPage } = await import('../auth/pages/RegisterPage.jsx');
const { ProtectedRoute } = await import('../../routes/ProtectedRoute.jsx');

const flush = async (ms = 25) => {
  await React.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    await Promise.resolve();
    await Promise.resolve();
  });
};

test('ENH-002 LegalPolicyPage renders published policy publicly and honest unavailable state when 404', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  let published = false;

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/legal/policies/terms')) {
      if (!published) {
        const err = new Error('Not found');
        err.response = { status: 404, data: { detail: { code: 'legal_policy_not_published' } } };
        throw err;
      }
      return {
        status: 200,
        data: {
          id: 'pol_t_1',
          policy_type: 'terms',
          version: '1.0.0',
          title: 'Terms & Conditions',
          product: 'Live Workspace',
          effective_date: '2026-12-19',
          company_name: 'Acme Legal Ops Ltd.',
          jurisdiction: 'Delaware, United States',
          contact_email: 'support@acme-ops.io',
          sections: [
            {
              number: 1,
              heading: 'Introduction and acceptance',
              blocks: [{ type: 'paragraph', text: 'Governing text for Acme Legal Ops Ltd.' }],
            },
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
    // 1. Unpublished -> honest unavailable state
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null } },
          React.createElement(
            MemoryRouter,
            { initialEntries: ['/terms'] },
            React.createElement(LegalPolicyPage, { policyType: 'terms' })
          )
        )
      );
    });
    await flush();
    assert.match(collectText(container), /Not Currently Published/i);

    // 2. Published -> displays version, effective date, company, jurisdiction, contact
    published = true;
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null } },
          React.createElement(
            MemoryRouter,
            { key: 'published', initialEntries: ['/terms'] },
            React.createElement(LegalPolicyPage, { policyType: 'terms' })
          )
        )
      );
    });
    await flush();
    const textOut = collectText(container);
    assert.match(textOut, /Terms & Conditions/);
    assert.match(textOut, /v\s*1\.0\.0/);
    assert.match(textOut, /2026-12-19/);
    assert.match(textOut, /Acme Legal Ops Ltd\./);
    assert.match(textOut, /Delaware, United States/);
    assert.match(textOut, /support@acme-ops\.io/);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});

test('ENH-002 RegisterPage requires two separate unchecked checkboxes and sends active policy versions', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  const regPayloads = [];

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/auth/providers')) {
      return { status: 200, data: { google: { enabled: true } }, headers: {}, config };
    }
    if (url.includes('/legal/policies')) {
      return {
        status: 200,
        data: {
          published: true,
          terms: { id: 'pol_t_1', version: '1.0.0' },
          privacy: { id: 'pol_p_1', version: '1.0.0' },
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/auth/register')) {
      regPayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      return { status: 201, data: { id: 'u_new', email: 'test@acme.io', email_verified: false }, headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null } },
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/auth/register'] },
              React.createElement(RegisterPage)
            )
          )
        )
      );
    });
    await flush();

    const checkboxes = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox'
    );
    assert.equal(checkboxes.length, 2);
    assert.equal(checkboxes[0].checked, false);
    assert.equal(checkboxes[1].checked, false);

    const inputs = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') !== 'checkbox'
    );
    const fullNameIn = inputs.find((i) => i.getAttribute('name') === 'fullName');
    const emailIn = inputs.find((i) => i.getAttribute('name') === 'email');
    const pwIn = inputs.find((i) => i.getAttribute('name') === 'password');
    const confirmIn = inputs.find((i) => i.getAttribute('name') === 'confirmPassword');
    const form = findDomNode(container, (el) => el.tagName === 'FORM');

    await React.act(async () => {
      getReactProps(fullNameIn).onChange({ target: { value: 'Alex Developer' } });
      getReactProps(emailIn).onChange({ target: { value: 'alex@acme-ops.io' } });
      getReactProps(pwIn).onChange({ target: { value: 'StrongPass123!' } });
      getReactProps(confirmIn).onChange({ target: { value: 'StrongPass123!' } });
      getReactProps(checkboxes[0]).onChange({ target: { checked: true } });
      // Leave Privacy Policy unchecked intentionally -> must block submission
    });
    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
    });
    await flush();
    assert.equal(regPayloads.length, 0);
    assert.match(collectText(container), /You must acknowledge the Privacy Policy/i);

    await React.act(async () => {
      getReactProps(checkboxes[1]).onChange({ target: { checked: true } });
    });
    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
    });
    await flush();
    assert.equal(regPayloads.length, 1);
    assert.equal(regPayloads[0].accept_terms, true);
    assert.equal(regPayloads[0].acknowledge_privacy, true);
    assert.equal(regPayloads[0].terms_version, '1.0.0');
    assert.equal(regPayloads[0].privacy_version, '1.0.0');
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    // Allow register's 1500ms redirect timer not to leak past test end
    await new Promise((r) => setTimeout(r, 1550));
  }
});

test('ENH-002 ProtectedRoute gates unaccepted user to /legal/accept and unlocks after confirmation', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  const acceptPayloads = [];
  let userState = {
    id: 'u_existing',
    email: 'existing@acme.io',
    organization_required: false,
    legal_acceptance_required: true,
    legal_acceptance_reason: 'reacceptance_required',
  };

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/legal/status')) {
      return {
        status: 200,
        data: {
          policies_published: true,
          requires_acceptance: userState.legal_acceptance_required,
          reason: userState.legal_acceptance_reason,
          terms: { id: 'pol_t_2', version: '2.0.0', effective_date: '2026-12-19' },
          privacy: { id: 'pol_p_1', version: '1.0.0', effective_date: '2026-12-19' },
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/legal/accept')) {
      acceptPayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      userState = { ...userState, legal_acceptance_required: false, legal_acceptance_reason: null };
      return { status: 200, data: { success: true, accepted: true, requires_acceptance: false }, headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  function StatefulAuth({ children }) {
    const [ctxUser, setCtxUser] = React.useState(userState);
    return React.createElement(
      AuthContext.Provider,
      {
        value: {
          isLoading: false,
          isAuthenticated: true,
          user: ctxUser,
          refreshUser: async () => {
            setCtxUser({ ...userState });
            return userState;
          },
        },
      },
      children
    );
  }

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          StatefulAuth,
          null,
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/workspace/dashboard'] },
              React.createElement(
                Routes,
                null,
                React.createElement(Route, {
                  path: '/legal/accept',
                  element: React.createElement(ProtectedRoute, null, React.createElement(LegalAcceptancePage)),
                }),
                React.createElement(Route, {
                  path: '/workspace/dashboard',
                  element: React.createElement(ProtectedRoute, null, React.createElement('div', null, 'Workspace Home')),
                })
              )
            )
          )
        )
      );
    });
    await flush();

    assert.match(collectText(container), /Updated Legal Policies Require Review/i);
    assert.doesNotMatch(collectText(container), /Workspace Home/);

    const checkboxes = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox'
    );
    assert.equal(checkboxes.length, 2);
    assert.equal(checkboxes[0].checked, false);
    assert.equal(checkboxes[1].checked, false);

    const form = findDomNode(container, (el) => el.tagName === 'FORM');
    await React.act(async () => {
      getReactProps(checkboxes[0]).onChange({ target: { checked: true } });
      getReactProps(checkboxes[1]).onChange({ target: { checked: true } });
    });
    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
    });
    await flush();

    assert.equal(acceptPayloads.length, 1);
    assert.equal(acceptPayloads[0].terms_version, '2.0.0');
    assert.equal(acceptPayloads[0].privacy_version, '1.0.0');
    assert.match(collectText(container), /Workspace Home/);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    authService.setCurrentUserCache(null);
  }
});

test('ENH-002 LandingPage removes unsupported SOC2/ISO/GDPR claims and March 2026 hardcoded modal', () => {
  const lpPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../pages/LandingPage.jsx');
  const src = fs.readFileSync(lpPath, 'utf8');
  assert.doesNotMatch(src, /SOC2|ISO 27001|GDPR|March 2026|legalModal|Tronix365 Cloud/);
  assert.match(src, /to="\/terms"/);
  assert.match(src, /to="\/privacy"/);
});

test('ENH-002 LegalPolicyPage conditionally displays Governing Law and Jurisdiction only when configured', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  let optionalFields = { governing_law: null, jurisdiction: null };

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/legal/policies/terms')) {
      return {
        status: 200,
        data: {
          id: 'pol_t_opt',
          policy_type: 'terms',
          version: '1.0.0',
          title: 'Terms & Conditions',
          product: 'Live Workspace',
          effective_date: '2026-12-19',
          company_name: 'Acme Legal Ops Ltd.',
          governing_law: optionalFields.governing_law,
          jurisdiction: optionalFields.jurisdiction,
          contact_email: 'support@acme-ops.io',
          sections: [
            {
              number: 13,
              heading: 'Governing law and disputes',
              blocks: [{ type: 'paragraph', text: 'Statutory rights preserved.' }],
            },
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
        React.createElement(
          AuthContext.Provider,
          { value: { isLoading: false, isAuthenticated: false, user: null } },
          React.createElement(
            MemoryRouter,
            { initialEntries: ['/terms'] },
            React.createElement(LegalPolicyPage, { key: 'without-opt', policyType: 'terms' })
          )
        )
      );
    });
    await flush();

    const textWithout = collectText(container);
    assert.doesNotMatch(textWithout, /Governing Law:/);
    assert.doesNotMatch(textWithout, /Governing Jurisdiction:/);

    optionalFields = { governing_law: 'laws of Singapore', jurisdiction: 'courts of Singapore' };
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isLoading: false, isAuthenticated: false, user: null } },
          React.createElement(
            MemoryRouter,
            { initialEntries: ['/terms'] },
            React.createElement(LegalPolicyPage, { key: 'with-opt', policyType: 'terms' })
          )
        )
      );
    });
    await flush();

    const textWith = collectText(container);
    assert.match(textWith, /Governing Law:\s*laws of Singapore/);
    assert.match(textWith, /Governing Jurisdiction:\s*courts of Singapore/);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});

test('ENH-002 Existing-user legal acceptance preserves invitation redirect without looping', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  const inviteCalls = [];
  let userState = {
    id: 'u_invitee',
    email: 'invitee@acme.io',
    organization_required: true,
    legal_acceptance_required: true,
    legal_acceptance_reason: 'acceptance_required',
  };

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/legal/status')) {
      return {
        status: 200,
        data: {
          policies_published: true,
          requires_acceptance: userState.legal_acceptance_required,
          reason: userState.legal_acceptance_reason,
          terms: { id: 'pol_t_1', version: '1.0.0', effective_date: '2026-12-19' },
          privacy: { id: 'pol_p_1', version: '1.0.0', effective_date: '2026-12-19' },
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/legal/accept')) {
      userState = { ...userState, legal_acceptance_required: false, legal_acceptance_reason: null };
      return { status: 200, data: { success: true, accepted: true, requires_acceptance: false }, headers: {}, config };
    }
    if (url.includes('/users/invitations/accept')) {
      inviteCalls.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      userState = { ...userState, organization_required: false, organization_id: 'org_1', role: 'member' };
      return {
        status: 200,
        data: { organization_id: 'org_1', role: 'member', email_verified_by_invitation: true },
        headers: {},
        config,
      };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  function StatefulAuth({ children }) {
    const [ctxUser, setCtxUser] = React.useState(userState);
    return React.createElement(
      AuthContext.Provider,
      {
        value: {
          isLoading: false,
          isAuthenticated: true,
          user: ctxUser,
          refreshUser: async () => {
            setCtxUser({ ...userState });
            return userState;
          },
        },
      },
      children
    );
  }

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          StatefulAuth,
          null,
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/auth/accept-invitation?token=inv-tok-1'] },
              React.createElement(
                Routes,
                null,
                React.createElement(Route, {
                  path: '/auth/accept-invitation',
                  element: React.createElement(AcceptInvitationPage),
                }),
                React.createElement(Route, {
                  path: '/legal/accept',
                  element: React.createElement(ProtectedRoute, null, React.createElement(LegalAcceptancePage)),
                })
              )
            )
          )
        )
      );
    });
    await flush();

    // Redirected straight to /legal/accept without calling acceptInvitation prematurely
    assert.equal(inviteCalls.length, 0);
    assert.match(collectText(container), /Review & Accept Legal Policies/i);

    const checkboxes = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox'
    );
    const form = findDomNode(container, (el) => el.tagName === 'FORM');
    await React.act(async () => {
      getReactProps(checkboxes[0]).onChange({ target: { checked: true } });
      getReactProps(checkboxes[1]).onChange({ target: { checked: true } });
    });
    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
    });
    await flush();

    // Redirected back to /auth/accept-invitation?token=inv-tok-1 and accepted cleanly
    assert.equal(inviteCalls.length, 1);
    assert.equal(inviteCalls[0].token, 'inv-tok-1');
    await new Promise((r) => setTimeout(r, 1300));
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    authService.setCurrentUserCache(null);
  }
});

test('BUG-013 LegalPolicyPage distinguishes 503 from 404 and recovers via Retry without /auth/me or /auth/csrf', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  let termsCalls = 0;
  let return503 = true;

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/auth/me') || url.includes('/auth/csrf')) {
      const err = new Error('Unauthorized');
      err.response = { status: 401, data: { detail: 'Unauthorized' } };
      throw err;
    }
    if (url.includes('/legal/policies/terms')) {
      termsCalls += 1;
      if (return503) {
        const err = new Error('Service Unavailable');
        err.response = {
          status: 503,
          data: {
            error: { code: 'service_unavailable', message: 'Database service is temporarily unavailable.' },
            detail: 'Database service is temporarily unavailable.',
          },
        };
        throw err;
      }
      return {
        status: 200,
        data: {
          id: 'pol_t_1',
          policy_type: 'terms',
          version: '1.0.0',
          title: 'Terms & Conditions',
          product: 'Live Workspace',
          effective_date: '2026-12-19',
          company_name: 'Tronix365',
          contact_email: 'shubham.tronix365@gmail.com',
          sections: [
            {
              number: 1,
              heading: 'Introduction and acceptance',
              blocks: [{ type: 'paragraph', text: 'Terms active after retry recovery.' }],
            },
          ],
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/legal/policies/privacy')) {
      const err = new Error('Not found');
      err.response = { status: 404, data: { detail: { code: 'legal_policy_not_published' } } };
      throw err;
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null, error: 'We could not verify your session' } },
          React.createElement(
            MemoryRouter,
            { initialEntries: ['/terms'] },
            React.createElement(LegalPolicyPage, { policyType: 'terms' })
          )
        )
      );
    });
    await flush();

    // 503 must show Temporarily Unavailable + Retry (NEVER "Not Currently Published")
    const errText = collectText(container);
    assert.match(errText, /Temporarily Unavailable/i);
    assert.doesNotMatch(errText, /Not Currently Published/i);
    const retryBtn = findDomNode(
      container,
      (el) => el.tagName === 'BUTTON' && /Retry/i.test(collectText(el))
    );
    assert.ok(retryBtn, 'Expected Retry button on 503 error state');

    // Retry recovers when backend becomes reachable
    return503 = false;
    await React.act(async () => {
      getReactProps(retryBtn).onClick?.();
    });
    await flush();
    assert.equal(termsCalls, 2);
    const okText = collectText(container);
    assert.match(okText, /Terms & Conditions/);
    assert.match(okText, /v\s*1\.0\.0/);
    assert.match(okText, /Terms active after retry recovery\./);

    // Genuine 404 shows Not Currently Published without Retry button
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null } },
          React.createElement(
            MemoryRouter,
            { key: 'privacy-404', initialEntries: ['/privacy'] },
            React.createElement(LegalPolicyPage, { policyType: 'privacy' })
          )
        )
      );
    });
    await flush();
    assert.match(collectText(container), /Privacy Policy — Not Currently Published/i);
    const retryOn404 = findDomNode(
      container,
      (el) => el.tagName === 'BUTTON' && /Retry/i.test(collectText(el))
    );
    assert.equal(retryOn404, null);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});

test('BUG-013 RegisterPage blocks registration & Google signup when /legal/policies returns 503 and recovers on Retry', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  let policyFail503 = true;
  let policyCalls = 0;
  const regPayloads = [];
  const googlePayloads = [];

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    if (url.includes('/auth/me') || url.includes('/auth/csrf')) {
      const err = new Error('Unauthorized');
      err.response = { status: 401, data: { detail: 'Unauthorized' } };
      throw err;
    }
    if (url.includes('/auth/providers')) {
      return { status: 200, data: { google: { enabled: true } }, headers: {}, config };
    }
    if (url.includes('/legal/policies')) {
      policyCalls += 1;
      if (policyFail503) {
        const err = new Error('Service Unavailable');
        err.response = {
          status: 503,
          data: {
            error: { code: 'service_unavailable', message: 'Database service is temporarily unavailable.' },
            detail: 'Database service is temporarily unavailable.',
          },
        };
        throw err;
      }
      return {
        status: 200,
        data: {
          published: true,
          terms: { id: 'pol_t_1', version: '1.0.0' },
          privacy: { id: 'pol_p_1', version: '1.0.0' },
        },
        headers: {},
        config,
      };
    }
    if (url.includes('/auth/register')) {
      regPayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      return { status: 201, data: { id: 'u_new', email: 'test@acme.io', email_verified: false }, headers: {}, config };
    }
    if (url.includes('/auth/google/start')) {
      googlePayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      return { status: 200, data: { authorization_url: 'https://accounts.google.com/o/oauth2/v2/auth?state=ok' }, headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  const root = createRoot(container);
  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          { value: { isAuthenticated: false, isLoading: false, user: null, error: 'We could not verify your session' } },
          React.createElement(
            ToastProvider,
            null,
            React.createElement(
              MemoryRouter,
              { initialEntries: ['/auth/register'] },
              React.createElement(RegisterPage)
            )
          )
        )
      );
    });
    await flush();

    // Policy load 503 banner with Retry must appear, and submit/Google must remain blocked
    assert.match(collectText(container), /Unable to verify active legal policies/i);
    const submitBtn = findDomNode(
      container,
      (el) => el.tagName === 'BUTTON' && el.getAttribute('type') === 'submit'
    );
    const googleBtn = findDomNode(
      container,
      (el) => el.tagName === 'BUTTON' && String(el.getAttribute('aria-label') || '').includes('Continue with Google')
    );
    assert.equal(submitBtn.disabled, true);
    assert.equal(googleBtn.disabled, true);

    const inputs = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') !== 'checkbox'
    );
    const checkboxes = findAllDomNodes(
      container,
      (el) => el.tagName === 'INPUT' && el.getAttribute('type') === 'checkbox'
    );
    const form = findDomNode(container, (el) => el.tagName === 'FORM');

    await React.act(async () => {
      getReactProps(inputs.find((i) => i.getAttribute('name') === 'fullName')).onChange({ target: { value: 'Alex Tester' } });
      getReactProps(inputs.find((i) => i.getAttribute('name') === 'email')).onChange({ target: { value: 'alex@acme-ops.io' } });
      getReactProps(inputs.find((i) => i.getAttribute('name') === 'password')).onChange({ target: { value: 'StrongPass123!' } });
      getReactProps(inputs.find((i) => i.getAttribute('name') === 'confirmPassword')).onChange({ target: { value: 'StrongPass123!' } });
      getReactProps(checkboxes[0]).onChange({ target: { checked: true } });
      getReactProps(checkboxes[1]).onChange({ target: { checked: true } });
    });
    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
      getReactProps(googleBtn).onClick?.();
    });
    await flush();
    assert.equal(regPayloads.length, 0);
    assert.equal(googlePayloads.length, 0);

    // Retry policy fetch -> recovers, shows (v1.0.0), and allows registration
    const retryBtn = findDomNode(
      container,
      (el) => el.tagName === 'BUTTON' && /Retry/i.test(collectText(el))
    );
    assert.ok(retryBtn);
    policyFail503 = false;
    await React.act(async () => {
      getReactProps(retryBtn).onClick?.();
    });
    await flush();

    assert.equal(policyCalls, 2);
    assert.match(collectText(container), /v1\.0\.0/);
    assert.equal(submitBtn.disabled, false);

    await React.act(async () => {
      getReactProps(form).onSubmit({ preventDefault() {} });
    });
    await flush();
    assert.equal(regPayloads.length, 1);
    assert.equal(regPayloads[0].terms_version, '1.0.0');
    assert.equal(regPayloads[0].privacy_version, '1.0.0');
    await new Promise((r) => setTimeout(r, 1550));
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
  }
});
