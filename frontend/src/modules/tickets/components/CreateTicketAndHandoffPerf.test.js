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

class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  constructor(url) {
    this.url = url;
    this.readyState = MockWebSocket.CONNECTING;
    this.listeners = new Map();
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) {
    this.listeners.get(type)?.delete(fn);
  }
  send() {}
  close() {
    this.readyState = MockWebSocket.CLOSED;
  }
}

const windowListeners = new Map();
const fakeBody = createFakeElement('body');
const fakeDocElem = createFakeElement('html');
fakeDocElem.appendChild(fakeBody);

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.WebSocket = MockWebSocket;
globalThis.CustomEvent = class CustomEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.detail = init.detail;
  }
};
globalThis.window = {
  location: { origin: 'http://localhost:3000', protocol: 'http:', hostname: 'localhost', host: 'localhost:3000' },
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
const { apiClient, authService } = await import('../../../services/api.js');
const { TicketHandoffTimeline } = await import('./TicketHandoffTimeline.jsx');
const { CreateTicketModal } = await import('./CreateTicketModal.jsx');
const { MemoryRouter } = await import('react-router-dom');
const { AuthContext } = await import('../../../context/AuthContext.jsx');
const { GlobalTopBar } = await import('../../../components/navigation/GlobalTopBar.jsx');

const flushMicrotasks = async (ms = 20) => {
  await React.act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
    await Promise.resolve();
    await Promise.resolve();
  });
};

test('ISSUE-006 TicketHandoffTimeline does not re-fetch /handoffs on parent re-renders with fresh empty array', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  let handoffCalls = 0;

  apiClient.defaults.adapter = async (config) => {
    if ((config.url || '').includes('/handoffs')) {
      handoffCalls += 1;
      return { status: 200, data: [], headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  function ParentTicker({ tick }) {
    // Pass a brand new [] on each parent tick, just like un-memoized parent state updates
    return React.createElement(TicketHandoffTimeline, {
      ticketId: 'tkt_perf_1',
      initialHandoffs: [],
      'data-tick': tick,
    });
  }

  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);

  try {
    await React.act(async () => {
      root.render(React.createElement(ParentTicker, { tick: 0 }));
    });
    await flushMicrotasks();

    for (let tick = 1; tick <= 6; tick += 1) {
      await React.act(async () => {
        root.render(React.createElement(ParentTicker, { tick }));
      });
    }
    await flushMicrotasks();

    assert.equal(handoffCalls, 1, `Expected single /handoffs fetch across parent re-renders, got ${handoffCalls}`);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    fakeBody.children.length = 0;
  }
});

test('BUG-005 CreateTicketModal prevents concurrent double-submits and reuses X-Idempotency-Key across timeout retries', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  globalThis.document.cookie = 'lw_csrf_token=test_csrf_token';
  authService.setCurrentUserCache({ id: 'u_owner', role: 'owner', organization_id: 'org_1' });

  const postAttempts = [];
  let mode = 'timeout'; // 'timeout' -> 'succeed'
  let resolveSlowPost = null;

  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    const method = (config.method || 'get').toLowerCase();
    if (url === '/projects') {
      return { status: 200, data: [{ id: 'proj_1', name: 'Core Platform', key: 'CORE' }], headers: {}, config };
    }
    if (url.includes('/projects/proj_1/members')) {
      return { status: 200, data: [{ id: 'u_owner', full_name: 'Owner User', role: 'owner' }], headers: {}, config };
    }
    if (url.includes('/tasks')) {
      return { status: 200, data: { items: [] }, headers: {}, config };
    }
    if (url === '/settings/sla') {
      return { status: 200, data: {}, headers: {}, config };
    }
    if (url === '/sla/policies') {
      return { status: 200, data: [], headers: {}, config };
    }
    if (method === 'post' && url === '/tickets') {
      const idemHeader = config.headers?.['X-Idempotency-Key'] || config.headers?.['x-idempotency-key'];
      postAttempts.push({
        idemKey: idemHeader,
        body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
      });
      if (mode === 'timeout') {
        await new Promise((resolve) => {
          resolveSlowPost = resolve;
        });
        const timeoutErr = new Error('timeout of 25000ms exceeded');
        timeoutErr.code = 'ECONNABORTED';
        timeoutErr.errorCode = 'timeout';
        timeoutErr.config = config;
        throw timeoutErr;
      }
      return {
        status: 201,
        data: { id: 'tkt_new_1', ticket_number: 'TKT-501', title: 'Gateway latency' },
        headers: {},
        config,
      };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  let createdTickets = [];
  let closedCount = 0;

  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);

  try {
    await React.act(async () => {
      root.render(
        React.createElement(CreateTicketModal, {
          isOpen: true,
          defaultProjectId: 'proj_1',
          onTicketCreated: (t) => createdTickets.push(t),
          onClose: () => {
            closedCount += 1;
          },
        })
      );
    });
    await flushMicrotasks();

    // Fill required fields: title and severity
    const titleInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-title');
    const severitySelect = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-severity');
    assert.ok(titleInput && severitySelect, 'Expected title and severity controls in CreateTicketModal');

    await React.act(async () => {
      getReactProps(titleInput).onChange({ target: { value: 'Gateway latency spike' } });
      getReactProps(severitySelect).onChange({ target: { value: 'critical' } });
    });

    const submitBtn = findDomNode(fakeBody, (n) => collectText(n).includes('Create Ticket') && n.tagName === 'BUTTON');
    assert.ok(submitBtn, 'Expected Create Ticket button');

    // Trigger rapid concurrent double clicks while first submission is in-flight
    await React.act(async () => {
      const click = getReactProps(submitBtn).onClick;
      click();
      click();
      await Promise.resolve();
      await Promise.resolve();
    });

    assert.equal(postAttempts.length, 1, 'Concurrent double-click must only send one POST /tickets request');
    assert.ok(postAttempts[0].idemKey, 'Expected X-Idempotency-Key header on POST /tickets');

    // Resolve the stalled request as an Axios timeout
    assert.ok(resolveSlowPost);
    await React.act(async () => {
      resolveSlowPost();
    });
    await flushMicrotasks();

    assert.equal(closedCount, 0, 'Modal must stay open after timeout');
    assert.ok(
      collectText(fakeBody).includes('timed out waiting for server confirmation'),
      'Expected non-destructive timeout retry guidance'
    );

    // Retry submission without changing fields -> MUST reuse the same X-Idempotency-Key
    mode = 'succeed';
    const retryBtn = findDomNode(fakeBody, (n) => collectText(n).includes('Create Ticket') && n.tagName === 'BUTTON');
    await React.act(async () => {
      getReactProps(retryBtn).onClick();
    });
    await flushMicrotasks();

    assert.equal(postAttempts.length, 2, 'Expected second attempt after user retry');
    assert.equal(postAttempts[1].idemKey, postAttempts[0].idemKey, 'Retry must reuse the exact X-Idempotency-Key');
    assert.equal(createdTickets.length, 1);
    assert.equal(closedCount, 1);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    fakeBody.children.length = 0;
  }
});

test('BUG-007 CreateTicketModal enables custom completion period for authorized members and hides it for viewers', async () => {
  const originalAdapter = apiClient.defaults.adapter;
  globalThis.document.cookie = 'lw_csrf_token=test_csrf_token';

  const submittedPayloads = [];
  apiClient.defaults.adapter = async (config) => {
    const url = config.url || '';
    const method = (config.method || 'get').toLowerCase();
    if (url === '/projects') {
      return {
        status: 200,
        data: [{ id: 'proj_1', name: 'Core Platform', key: 'CORE', organization_id: 'org_1' }],
        headers: {},
        config,
      };
    }
    if (url.includes('/projects/proj_1/members')) {
      return { status: 200, data: [], headers: {}, config };
    }
    if (url.includes('/tasks')) {
      return { status: 200, data: { items: [] }, headers: {}, config };
    }
    if (url === '/settings/sla') {
      return { status: 200, data: {}, headers: {}, config };
    }
    if (url === '/sla/policies') {
      return { status: 200, data: [], headers: {}, config };
    }
    if (method === 'post' && url === '/tickets') {
      submittedPayloads.push(typeof config.data === 'string' ? JSON.parse(config.data) : config.data);
      return { status: 201, data: { id: 'tkt_custom_1', ticket_number: 'TKT-901' }, headers: {}, config };
    }
    return { status: 200, data: {}, headers: {}, config };
  };

  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);

  try {
    // 1. Authorized regular member sees and submits custom completion period
    authService.setCurrentUserCache({ id: 'u_mem', role: 'member', organization_id: 'org_1' });
    await React.act(async () => {
      root.render(
        React.createElement(CreateTicketModal, {
          isOpen: true,
          defaultProjectId: 'proj_1',
          onTicketCreated: () => {},
          onClose: () => {},
        })
      );
    });
    await flushMicrotasks();

    const deadlineInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-deadline-override');
    assert.ok(deadlineInput, 'Expected custom completion period input for authorized member');

    const titleInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-title');
    const severitySelect = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-severity');
    const futureLocal = new Date(Date.now() + 72 * 3600 * 1000).toISOString().slice(0, 16);

    await React.act(async () => {
      getReactProps(titleInput).onChange({ target: { value: 'Member custom deadline ticket' } });
      getReactProps(severitySelect).onChange({ target: { value: 'major' } });
      getReactProps(deadlineInput).onChange({ target: { value: futureLocal } });
    });

    const submitBtn = findDomNode(fakeBody, (n) => collectText(n).includes('Create Ticket') && n.tagName === 'BUTTON');
    await React.act(async () => {
      getReactProps(submitBtn).onClick();
    });
    await flushMicrotasks();

    assert.equal(submittedPayloads.length, 1);
    assert.ok(submittedPayloads[0].deadline, 'Expected custom deadline in POST /tickets payload');

    // 2. Read-only viewer must not see custom completion period control
    authService.setCurrentUserCache({ id: 'u_view', role: 'viewer', organization_id: 'org_1' });
    await React.act(async () => {
      root.render(
        React.createElement(CreateTicketModal, {
          isOpen: false,
          defaultProjectId: 'proj_1',
          onTicketCreated: () => {},
          onClose: () => {},
        })
      );
    });
    await React.act(async () => {
      root.render(
        React.createElement(CreateTicketModal, {
          isOpen: true,
          defaultProjectId: 'proj_1',
          onTicketCreated: () => {},
          onClose: () => {},
        })
      );
    });
    await flushMicrotasks();

    const viewerDeadlineInput = findDomNode(fakeBody, (n) => getReactProps(n)?.id === 'create-ticket-deadline-override');
    assert.equal(viewerDeadlineInput, null, 'Viewer must not render custom completion period input');
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    apiClient.defaults.adapter = originalAdapter;
    fakeBody.children.length = 0;
  }
});

test('BUG-008 GlobalTopBar displays Create Action label on quick-create menu button', async () => {
  authService.setCurrentUserCache({ id: 'u_mem', full_name: 'Member User', role: 'member', organization_id: 'org_1' });
  const container = createFakeElement('div');
  fakeBody.appendChild(container);
  const root = createRoot(container);
  let toggled = 0;

  try {
    await React.act(async () => {
      root.render(
        React.createElement(
          AuthContext.Provider,
          {
            value: {
              user: { id: 'u_mem', full_name: 'Member User', role: 'member', organization_id: 'org_1' },
              logout: async () => {},
            },
          },
          React.createElement(
            MemoryRouter,
            null,
            React.createElement(GlobalTopBar, {
              onTogglePlusMenu: () => {
                toggled += 1;
              },
              isPlusMenuOpen: false,
            })
          )
        )
      );
    });
    await flushMicrotasks();

    const actionBtn = findDomNode(container, (n) => getReactProps(n)?.id === 'create-action-btn');
    assert.ok(actionBtn, 'Expected GlobalTopBar create-action-btn');
    assert.equal(collectText(actionBtn).includes('Create Action'), true);
    assert.equal(collectText(actionBtn).includes('New Ticket'), false);

    await React.act(async () => {
      getReactProps(actionBtn).onClick();
    });
    assert.equal(toggled, 1);
  } finally {
    await React.act(async () => {
      root.unmount();
    });
    fakeBody.children.length = 0;
  }
});
