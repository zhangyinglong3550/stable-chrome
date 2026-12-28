// Execute the actual worker with a fake Chrome runtime and a deterministic clock.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../extension/background.js'), 'utf8');
const drain = () => new Promise(resolve => setImmediate(resolve));
const response = (data = {}) => ({ ok: true, json: async () => ({ ok: true, ...data }) });

async function worker({ failures = 0, blockExecution = false, blockHello = false } = {}) {
  let now = 1000;
  const timers = new Set();
  const polls = [], results = [], hellos = [], events = {};
  let alarm, dispatches = 0, reloads = 0;
  function schedule(fn, ms, repeat = false) {
    const task = { at: now + ms, fn, repeat, ms };
    timers.add(task);
    return task;
  }
  function listener(name) {
    return { addListener(fn) { events[name] = fn; } };
  }
  const storage = { get: async () => ({}), set: async () => {} };
  const chrome = {
    runtime: {
      id: 'test', getManifest: () => ({ version: '0.2.4' }), reload: () => reloads++,
      onStartup: listener('startup'), onInstalled: listener('installed'), onMessage: listener('message'),
    },
    alarms: { get: async () => alarm, create: (name, props) => { alarm = { name, ...props }; },
      onAlarm: listener('alarm') },
    storage: { local: storage, session: storage },
    debugger: { onEvent: listener('debugger') },
    tabGroups: { query: async () => [] },
    tabs: { onCreated: listener('tab'), onActivated: listener('activated'), get: async () => ({url:'https://example.org/'}) },
    windows: { onFocusChanged: listener('window') },
    scripting: { executeScript: async () => {
      dispatches++;
      if (blockExecution) return new Promise(() => {});
      return [{ result: { ok: true, value: 1 } }];
    } },
  };
  const sandbox = vm.createContext({
    chrome, AbortController, URLSearchParams, Date: { now: () => now }, crypto: { randomUUID: () => 'unit' },
    console: { warn() {}, error: console.error, log() {} },
    setTimeout: schedule, setInterval: (fn, ms) => schedule(fn, ms, true),
    clearInterval: t => timers.delete(t), clearTimeout: t => timers.delete(t),
    fetch: async (url, init) => {
      const route = new URL(url).pathname;
      if (route === '/ext/hello') {
        hellos.push({ now, body: JSON.parse(init.body), signal: init.signal });
        if (failures-- > 0) throw Error('bridge down');
        if (blockHello) return new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(Error('timeout'))));
        return response();
      }
      if (route === '/ext/result') {
        results.push(JSON.parse(init.body));
        return response({ accepted: true });
      }
      if (route !== '/ext/poll') throw Error('unknown route');
      return new Promise((resolve, reject) => {
        polls.push({ signal: init.signal, reply: cmd => resolve(response({cmd})), reject, url });
      });
    },
  });
  vm.runInContext(source, sandbox);
  await drain();
  return {
    hellos, polls, results, events,
    get dispatches() { return dispatches; }, get reloads() { return reloads; },
    alarm() { events.alarm(alarm); },
    async step(ms, runTimers = true) {
      now += ms;
      if (runTimers) {
        for (const t of [...timers]) {
          if (t.at > now || !timers.has(t)) continue;
          timers.delete(t);
          if (t.repeat) { t.at = now + t.ms; timers.add(t); }
          t.fn();
        }
      }
      await drain();
    },
  };
}

const command = expiresAt => ({ id: 'cmd', type: 'eval', expiresAt, params: { tabId: 1, expression: '1' } });

test('bridge outage backs off to 8s, then resumes without an alarm', async () => {
  const w = await worker({ failures: 6 });
  for (const ms of [500, 1000, 2000, 4000, 8000, 8000]) await w.step(ms);
  assert.deepEqual(w.hellos.map(h => h.now), [1000, 1500, 2500, 4500, 8500, 16500, 24500]);
  assert.equal(w.polls.length, 1);
  assert.match(w.polls[0].url, /waitMs=15000/);
});

test('hello and poll have separate abort limits and retry', async () => {
  const hang = await worker({ blockHello: true });
  await hang.step(3000);
  assert.equal(hang.hellos[0].signal.aborted, true);
  await hang.step(500);
  assert.equal(hang.hellos.length, 2);
  const w = await worker();
  await w.step(24999);
  assert.equal(w.polls[0].signal.aborted, false);
  await w.step(1);
  assert.equal(w.polls[0].signal.aborted, true);
  w.polls[0].reject(Error('aborted'));
  await drain();
  await w.step(500);
  assert.equal(w.polls.length, 2);
});

test('alarm after sleep aborts old poll and ignores its late callback', async () => {
  const w = await worker();
  await w.step(36000, false);
  w.alarm();
  await drain();
  assert.equal(w.polls[0].signal.aborted, true);
  assert.equal(w.polls.length, 2);
  w.polls[0].reply(command(50000));
  await drain();
  assert.equal(w.dispatches, 0);
  assert.equal(w.results.length, 0);
  assert.match(w.polls[1].url, /generation=2/);
});

test('expired commands never dispatch, next live command runs once', async () => {
  const w = await worker();
  w.polls[0].reply(command(999));
  await drain();
  assert.equal(w.dispatches, 0);
  w.polls[1].reply(command(9000));
  await drain();
  assert.equal(w.dispatches, 1);
  assert.equal(w.results.length, 1);
  assert.equal(w.results[0].generation, 1);
  assert.equal(w.hellos.some(h => h.body.executingId === 'cmd'), true);
});

test('long command heartbeats without concurrent poll and recovers at its deadline', async () => {
  const w = await worker({ blockExecution: true });
  w.polls[0].reply(command(51000));
  await drain();
  await w.step(40000);
  w.alarm();
  await drain();
  assert.equal(w.polls.length, 1);
  assert.equal(w.hellos.at(-1).body.event, 'alarm');
  await w.step(10000);
  assert.equal(w.polls.length, 2);
  assert.equal(w.results.length, 0);
  assert.equal(w.dispatches, 1);
  assert.equal(w.hellos.at(-1).body.event, 'command-timeout');
});

test('startup wakes once, popup reaches worker independently and reload waits for ack', async () => {
  const w = await worker();
  w.events.installed(); w.events.startup(); w.events.activated(); w.events.window();
  await drain();
  assert.equal(w.polls.length, 1);
  let ack;
  w.events.message({ type: 'stable-chrome-wake' }, { id: 'test' }, r => { ack = r; });
  await drain();
  assert.equal(ack.generation, 2);
  assert.equal(w.polls[0].signal.aborted, true);
  w.polls[1].reply({ id: 'reload', type: 'reloadExtension', expiresAt: 5000 });
  await drain();
  assert.equal(w.results[0].id, 'reload');
  assert.equal(w.reloads, 1);
});
