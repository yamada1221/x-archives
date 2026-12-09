const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../extensions/mute-screen-capture/archive-bridge.js'), 'utf8');

function setup() {
  const listeners = [], sent = [], posted = [];
  let now = 1_000_000;
  const window = {
    addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); },
    postMessage: (data, origin) => posted.push({ data, origin }),
  };
  window.top = window;
  const chrome = { runtime: { sendMessage: async message => { sent.push(message); return { ok: true, jobs: [] }; } } };
  class Clock extends Date { static now() { return now; } }
  vm.runInContext(source, vm.createContext({ window, location: { origin: 'https://yamada1221.github.io', pathname: '/x-archives/' }, chrome, Date: Clock }));
  const send = async type => {
    for (const fn of listeners) await fn({ source: window, origin: 'https://yamada1221.github.io',
      data: { type, requestId: 'r' + sent.length, owner: 'yamada1221', repo: 'x-archives', path: 'data/artists.json' } });
  };
  return { send, sent, posted, elapse: ms => { now += ms; } };
}

test('a scan request right after a status poll still reaches the extension', async () => {
  const a = setup();
  await a.send('X_TRACKER_AUTO_STATUS');
  await a.send('X_TRACKER_AUTO_REFRESH');
  assert.deepEqual(a.sent.map(m => m.type), ['AUTO_PAGE_STATUS', 'AUTO_PAGE_REFRESH']);
  assert.equal(a.posted.length, 2);
});

test('repeated requests of the same type are still rate-limited', async () => {
  const a = setup();
  await a.send('X_TRACKER_AUTO_STATUS');
  await a.send('X_TRACKER_AUTO_STATUS');
  assert.equal(a.sent.length, 1);
  a.elapse(1000);
  await a.send('X_TRACKER_AUTO_STATUS');
  assert.equal(a.sent.length, 2);
});
