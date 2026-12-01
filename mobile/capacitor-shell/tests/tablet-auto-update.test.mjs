import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../profiles/mining_master_tablet/assets/tablet/field-identity.js', import.meta.url), 'utf8');
const login = '/mining-master/tablet/login/';
const token = '7cd577fa-f06c-47ac-a3f2-7a608c137034';

function load({ state = {}, read, path = login, inputs = [], dialogs = [], focused = false, indicator = null, link = "unknown" } = {}) {
  const messages = [];
  const events = new Map();
  const document = {
    readyState: 'loading',
    activeElement: { matches: () => focused },
    addEventListener: (name, callback) => events.set(name, callback),
    querySelector: (selector) => selector === '.app-connection-dot' ? indicator : null,
    querySelectorAll: (selector) => selector === 'dialog[open], [aria-modal=true]' ? dialogs : inputs,
  };
  const window = {
    addEventListener() {}, fetch() {},
    getComputedStyle: (dialog) => ({ visibility: dialog.visibility }),
    FieldTransport: { status: { link } },
    CopperFieldPage: { postMessage: (value) => messages.push(JSON.parse(value)) },
    FieldLedger: { read: read ?? (async () => ({
      storage_ok: true, snapshot_ready: true, locked: true, actor: null,
      pending_count: 0, blocked_count: 0, outbox: [], shift: { is_open: false }, shifts: {}, ...state,
    })) },
  };
  const location = { pathname: path };
  vm.runInNewContext(source, { window, document, location, TextEncoder,
    HTMLFormElement: class {}, crypto: { subtle: { digest: async () => new Uint8Array(32).buffer } } });
  document.readyState = 'complete';
  return { identity: window.FieldIdentity, messages, submit: events.get('submit') };
}

test('does not reserve an update while any local shift is open', async () => {
  for (const state of [{ shift: { is_open: true } }, { shifts: { earlier: { is_open: true } } }]) {
    const { identity, messages } = load({ state });
    await identity.reserveUpdate(token);
    assert.equal(messages[0].state, 'shift');
  }
});

test('verified tablet connection stays green with a conflict and red on network loss', async () => {
  for (const [link, color, label] of [
    ['ok', '#58df52', /Связь с сервером есть/],
    ['weak', '#ffd45b', /Обмен с сервером ограничен/],
    ['lost', '#ff5a50', /Связь с сервером потеряна/],
  ]) {
    const colors = new Map();
    const indicator = { dataset: {}, style: { setProperty: (name, value) => colors.set(name, value) }, setAttribute() {} };
    const { identity } = load({ link, indicator, state: { pending_count: 2, blocked_count: 1 } });
    await identity.paint();
    assert.equal(colors.get('--app-connection-color'), color);
    assert.match(indicator.title, label);
    assert.match(indicator.title, /Нужна сверка: 1/);
    assert.equal(indicator.dataset.fieldPending, 'true');
  }
});

test('defers for pending actions, missing journal, active board or typed credentials', async () => {
  for (const config of [
    { state: { pending_count: 1 }, reason: 'queue' }, { state: { storage_ok: false }, reason: 'journal' },
    { state: { snapshot_ready: false }, reason: 'journal' }, { state: { locked: false } },
    { read: async () => { throw new Error('journal unavailable'); }, reason: 'journal' },
    { path: '/mining-master/tablet/' }, { focused: true },
    { inputs: [{ name: 'phone', value: '9' }] }, { inputs: [{ name: 'access_code', value: '1' }] },
  ]) {
    const { identity, messages } = load(config);
    await identity.reserveUpdate(token);
    assert.equal(messages[0].state, config.reason || 'waiting');
  }
});

test('reserves only the empty handover screen and gates login until the reservation is released', async () => {
  const { identity, messages, submit } = load({ inputs: [{ name: 'phone', value: '+7' }] });
  await identity.reserveUpdate(token);
  assert.deepEqual(messages, [{ op: 'tablet_update_window', token, state: 'ready' }]);
  await assert.rejects(identity.signIn('9000000012', '123456'), /Устанавливается обновление/);
  let prevented = false;
  submit({ preventDefault: () => { prevented = true; }, stopImmediatePropagation() {} });
  assert.equal(prevented, true);
  identity.releaseUpdate(token);
  await identity.reserveUpdate(token);
  assert.equal(messages.length, 2);
});

test('reserves at the empty entry screen with a hidden confirmation dialog', async () => {
  const dialog = {
    closest: () => ({}),
    getClientRects: () => [],
    visibility: 'visible',
  };
  const { identity, messages } = load({ dialogs: [dialog] });
  await identity.reserveUpdate(token);
  assert.equal(messages[0].state, 'ready');
});

test('waits for a displayed confirmation dialog to close', async () => {
  const dialog = {
    closest: () => null,
    getClientRects: () => [{}],
    visibility: 'visible',
  };
  const { identity, messages } = load({ dialogs: [dialog] });
  await identity.reserveUpdate(token);
  assert.equal(messages[0].state, 'waiting');
});
