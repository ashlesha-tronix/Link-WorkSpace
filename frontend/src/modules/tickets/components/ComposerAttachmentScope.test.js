import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const FRONTEND_SRC = path.resolve(__dirname, '../../..');

// Verify composer components explicitly request pending scopes while ticketsService/discussionsService
// append scope only when requested, preserving direct attachment uploads elsewhere.
test('ticketsService.addAttachment appends scope to FormData only when provided', async () => {
  const calls = [];
  const originalFormData = globalThis.FormData;
  const originalFile = globalThis.File;

  class MockFormData {
    constructor() {
      this.entries = [];
    }
    append(k, v) {
      this.entries.push([k, v]);
    }
    has(k) {
      return this.entries.some(([key]) => key === k);
    }
    get(k) {
      const found = this.entries.find(([key]) => key === k);
      return found ? found[1] : null;
    }
  }
  class MockFile {
    constructor(name) {
      this.name = name;
    }
  }

  globalThis.FormData = MockFormData;
  globalThis.File = MockFile;
  try {
    // Load ticketsService source with mocked apiClient using node esbuild transform
    const esbuild = (await import('esbuild')).default;
    const raw = fs.readFileSync(path.join(FRONTEND_SRC, 'services/ticketsService.js'), 'utf8');
    const transformed = esbuild.transformSync(raw, { loader: 'js', format: 'cjs' }).code;
    const apiClientMock = {
      post: async (url, payload, config) => {
        calls.push({ url, payload, config });
        return { data: { id: 'att-1' } };
      },
    };
    const noop = () => {};
    const moduleObj = { exports: {} };
    const requireMock = () => ({
      apiClient: apiClientMock,
      authService: {},
      buildWebSocketUrl: noop,
      notifyWorkspaceAccessRevoked: noop,
      refreshAuthSessionForWebSocket: noop,
      resolveApiUrl: noop,
      subscribeToManagedWebSocket: noop,
    });
    const factory = new Function('require', 'module', 'exports', transformed);
    factory(requireMock, moduleObj, moduleObj.exports);
    const { ticketsService } = moduleObj.exports;

    await ticketsService.addAttachment('tkt-1', new MockFile('note.png'), null, { scope: 'pending_comment' });
    await ticketsService.addAttachment('tkt-1', new MockFile('direct.png'));

    assert.equal(calls.length, 2);
    assert.equal(calls[0].payload.get('scope'), 'pending_comment');
    assert.equal(calls[1].payload.get('scope'), null);
  } finally {
    globalThis.FormData = originalFormData;
    globalThis.File = originalFile;
  }
});

test('discussionsService.uploadAttachment appends pending_discussion scope when provided', async () => {
  const calls = [];
  const originalFormData = globalThis.FormData;

  class MockFormData {
    constructor() {
      this.entries = [];
    }
    append(k, v) {
      this.entries.push([k, v]);
    }
    has(k) {
      return this.entries.some(([key]) => key === k);
    }
    get(k) {
      const found = this.entries.find(([key]) => key === k);
      return found ? found[1] : null;
    }
  }

  globalThis.FormData = MockFormData;
  try {
    const esbuild = (await import('esbuild')).default;
    const raw = fs.readFileSync(path.join(FRONTEND_SRC, 'services/discussionsService.js'), 'utf8');
    const transformed = esbuild.transformSync(raw, { loader: 'js', format: 'cjs' }).code;
    const apiClientMock = {
      post: async (url, payload, config) => {
        calls.push({ url, payload, config });
        return { data: { id: 'disc-att-1' } };
      },
    };
    const moduleObj = { exports: {} };
    const requireMock = () => ({ apiClient: apiClientMock });
    const factory = new Function('require', 'module', 'exports', transformed);
    factory(requireMock, moduleObj, moduleObj.exports);
    const { discussionsService } = moduleObj.exports;

    await discussionsService.uploadAttachment('new', { name: 'spec.pdf' }, null, { scope: 'pending_discussion' });
    await discussionsService.uploadAttachment('disc-1', { name: 'reply.png' }, null, { scope: 'pending_discussion' });
    await discussionsService.uploadAttachment('disc-1', { name: 'post.png' });

    assert.equal(calls.length, 3);
    assert.equal(calls[0].url, '/discussions/attachments');
    assert.equal(calls[0].payload.get('scope'), 'pending_discussion');
    assert.equal(calls[1].url, '/discussions/disc-1/attachments');
    assert.equal(calls[1].payload.get('scope'), 'pending_discussion');
    assert.equal(calls[2].payload.get('scope'), null);
  } finally {
    globalThis.FormData = originalFormData;
  }
});

test('all ticket and discussion comment/handoff composers pass pending scopes and clean up removed files', () => {
  const commentBox = fs.readFileSync(path.join(FRONTEND_SRC, 'modules/tickets/components/TicketCommentBox.jsx'), 'utf8');
  const passModal = fs.readFileSync(path.join(FRONTEND_SRC, 'modules/tickets/components/PassOrReassignModal.jsx'), 'utf8');
  const reassignModal = fs.readFileSync(path.join(FRONTEND_SRC, 'modules/tickets/components/ReassignTicketModal.jsx'), 'utf8');
  const discPicker = fs.readFileSync(path.join(FRONTEND_SRC, 'modules/discussions/components/DiscussionAttachmentPicker.jsx'), 'utf8');

  assert.match(commentBox, /scope:\s*['"]pending_comment['"]/);
  assert.match(commentBox, /ticketsService\.deleteAttachment/);
  assert.match(passModal, /scope:\s*['"]pending_comment['"]/);
  assert.match(reassignModal, /scope:\s*['"]pending_comment['"]/);
  assert.match(discPicker, /scope:\s*['"]pending_discussion['"]/);
  assert.match(discPicker, /discussionsService\.deleteAttachment/);
});
