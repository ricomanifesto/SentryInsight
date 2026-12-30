// The live check's time limit and the waits an origin asks for. The clock is
// virtual: requests and waits move it, and nothing here waits for real.
const assert = require('node:assert/strict');
const test = require('node:test');

const { cli } = require('../kit/_runtime');
const { loadSiteConfig } = require('../kit/config');
const { inventoryText } = require('../kit/canonical');
const { LAYOUT } = require('../kit/release');
const { proveServing } = require('../kit/proof');
const { GIT_ENV, sha256, siteConfig } = require('./helpers');
const { createWorld } = require('./world');

const ORIGIN = 'https://sentrydigest.ricomanifesto.com/';
const START = Date.parse('2026-12-30T12:00:00.000Z');
const MINUTE = 60_000;

function virtualClock() {
  const clock = { ms: 0, waits: [] };
  clock.monotonic = () => clock.ms;
  clock.now = () => new Date(START + clock.ms);
  clock.sleep = async (ms) => {
    clock.waits.push(ms);
    clock.ms += ms;
  };
  return clock;
}

// An origin that serves one exact release. Requests that start together also
// end together. `answer` replaces the response to a path when it returns one.
function liveOrigin(clock, { files = 12, costMs = 0, ignoresTimeout = false, answer = () => undefined } = {}) {
  const paths = Array.from({ length: files }, (_, index) => `page-${String(index).padStart(3, '0')}.html`);
  const release = {
    releaseKey: 'a'.repeat(64),
    releaseRef: 'b'.repeat(40),
    descriptorBytes: Buffer.from(JSON.stringify({ release_key: 'a'.repeat(64) })),
    payloadEntries: paths.map((path) => ({ path, sha256: sha256(path) })),
  };
  const receipt = JSON.stringify({
    release_key: release.releaseKey,
    git_commit_sha: release.releaseRef,
    git_ref: 'vercel-production',
    repository: 'ricomanifesto/SentryDigest',
    environment: 'production',
    production_host: new URL(ORIGIN).host,
  });
  const bodies = new Map([
    ...paths.map((path) => [path, path]),
    [LAYOUT.descriptor, release.descriptorBytes],
    [LAYOUT.receipt, receipt],
  ]);
  bodies.set(LAYOUT.listing, inventoryText([...bodies].map(([path, body]) => ({ path, sha256: sha256(body) }))));
  const requests = [];
  async function fetchUrl(url, { timeoutMs } = {}) {
    const path = url.slice(ORIGIN.length);
    requests.push({ path, at: clock.ms, timeoutMs });
    const cutOff = !ignoresTimeout && timeoutMs < costMs;
    const endsAt = clock.ms + (cutOff ? timeoutMs : costMs);
    await null;
    clock.ms = Math.max(clock.ms, endsAt);
    if (cutOff) throw new DOMException('The operation was aborted due to timeout', 'TimeoutError');
    const replaced = await answer(path, requests.length);
    if (replaced) return replaced;
    return bodies.has(path) ? { status: 200, body: bodies.get(path) } : { status: 404, body: '' };
  }
  return {
    release,
    requests,
    fetchUrl,
    wholeCheck: [
      LAYOUT.listing, LAYOUT.descriptor, LAYOUT.receipt, ...paths, LAYOUT.adapter, LAYOUT.providerConfig,
    ],
  };
}

const check = (clock, origin, options = {}) => proveServing({
  config: loadSiteConfig(siteConfig()),
  release: origin.release,
  fetchUrl: origin.fetchUrl,
  monotonic: clock.monotonic,
  now: clock.now,
  sleep: clock.sleep,
  ...options,
});

const refusal = (status, retryAfter) => ({
  status,
  headers: new Headers(retryAfter === undefined ? {} : { 'Retry-After': retryAfter }),
  body: '',
});

test('a normal check keeps its requests, their order, its six attempts and its backoff', async () => {
  const clock = virtualClock();
  const origin = liveOrigin(clock, { answer: (_path, count) => (count <= 5 ? { status: 404 } : undefined) });
  const proved = await check(clock, origin);
  assert.deepEqual(clock.waits, [10_000, 20_000, 40_000, 80_000, 160_000]);
  assert.deepEqual(proved.failures, []);
  assert.equal(proved.ok, true);
  assert.deepEqual(origin.requests.map(({ path }) => path), [
    ...Array(5).fill(LAYOUT.listing), ...origin.wholeCheck,
  ]);

  const stale = virtualClock();
  const never = liveOrigin(stale, { answer: () => ({ status: 404 }) });
  const failed = await check(stale, never);
  assert.deepEqual(failed.failures, ['listing returned 404']);
  assert.equal(never.requests.length, 6);
  assert.deepEqual(stale.waits, [10_000, 20_000, 40_000, 80_000, 160_000]);
});

test('all attempts and waits of a check share one ten-minute limit', async () => {
  const clock = virtualClock();
  // Every attempt reads all 108 files before the last one turns out wrong.
  const origin = liveOrigin(clock, {
    files: 108,
    costMs: 5_000,
    answer: (path) => (path === 'page-107.html' ? { status: 404 } : undefined),
  });
  const proof = await check(clock, origin);
  assert.equal(proof.ok, false);
  assert.match(proof.failures[0], /stopped after attempt 4 of 6: the next wait does not fit its 600-second limit/);
  assert.match(proof.failures[1], /page-107\.html returned 404/);
  assert.deepEqual(clock.waits, [10_000, 20_000, 40_000]);
  assert.ok(clock.ms <= 10 * MINUTE, `the check took ${clock.ms} ms`);
});

test('one attempt with many slow files ends at the limit and cuts off its last requests', async () => {
  const clock = virtualClock();
  const origin = liveOrigin(clock, { files: 108, costMs: 29_000 });
  // A wall clock that stands still must not extend the limit.
  const proof = await check(clock, origin, { now: () => new Date(START) });
  assert.equal(proof.ok, false);
  assert.deepEqual(proof.failures, ['live check reached its 600-second limit']);
  assert.equal(clock.ms, 10 * MINUTE);
  assert.deepEqual(clock.waits, []);
  // Twenty full rounds take 580 seconds, so the next one may take only 20.
  assert.deepEqual(origin.requests.slice(-6).map(({ at, timeoutMs }) => [at, timeoutMs]), Array(6).fill([580_000, 20_000]));
});

test('an answer that arrives after the limit starts nothing more and never proves the release', async () => {
  // The last request starts in time but ends late, and every byte is right.
  const clock = virtualClock();
  const late = liveOrigin(clock, { files: 1, costMs: 21_000, ignoresTimeout: true });
  const proof = await check(clock, late, { attempts: 1, timeLimitMs: 120_000 });
  assert.equal(late.requests.length, late.wholeCheck.length);
  assert.equal(proof.ok, false);
  assert.deepEqual(proof.failures, ['live check reached its 120-second limit']);
  assert.equal(proof.served_digest, undefined);

  const early = virtualClock();
  const cut = liveOrigin(early, { files: 1, costMs: 21_000, ignoresTimeout: true });
  assert.equal((await check(early, cut, { attempts: 1, timeLimitMs: 40_000 })).ok, false);
  assert.deepEqual(cut.requests.map(({ path }) => path), [LAYOUT.listing, LAYOUT.descriptor]);
});

test('a requested wait replaces a shorter backoff, in seconds or as an HTTP date', async () => {
  // The first refusal arrives at 12:00:00 on the virtual clock.
  for (const [value, waits] of [
    ['45', [45_000]],
    ['3', [10_000]],
    ['Wed, 30 Dec 2026 12:00:45 GMT', [45_000]],
    ['Wednesday, 30-Dec-26 12:00:45 GMT', [45_000]],
    ['Wed Dec 30 12:00:45 2026', [45_000]],
    ['Wed, 30 Dec 2026 11:00:00 GMT', [10_000]],
  ]) {
    const clock = virtualClock();
    const origin = liveOrigin(clock, { answer: (_path, count) => (count === 1 ? refusal(429, value) : undefined) });
    assert.equal((await check(clock, origin)).ok, true, value);
    assert.deepEqual(clock.waits, waits, value);
  }
});

test('an unreadable or misplaced requested wait is ignored', async () => {
  const listing = (response) => (_path, count) => (count === 1 ? response : undefined);
  for (const [name, answer] of [
    ...['', 'soon', '-45', '45.5', '45 seconds', '2027-01-01', 'Wed, 99 Foo 2027 12:00:45 GMT'].map((value) => [
      `"${value}"`, listing(refusal(429, value)),
    ]),
    ['on a redirect', listing(refusal(302, '45'))],
  ]) {
    const clock = virtualClock();
    const origin = liveOrigin(clock, { answer });
    assert.equal((await check(clock, origin)).ok, true, name);
    assert.deepEqual(clock.waits, [10_000], name);
  }
});

test('the longest wait asked for in an attempt wins, even beside a failed request', async () => {
  const asked = { 'page-000.html': '30', 'page-003.html': '60' };
  for (const broken of [undefined, 'page-001.html']) {
    const clock = virtualClock();
    const origin = liveOrigin(clock, {
      answer(path, count) {
        if (count > 9) return undefined;
        if (path === broken) throw new Error('ECONNRESET');
        // The longest wait also arrives last.
        if (path === 'page-002.html') {
          return new Promise((resolve) => setImmediate(resolve, refusal(503, '90')));
        }
        return asked[path] && refusal(503, asked[path]);
      },
    });
    assert.equal((await check(clock, origin)).ok, true);
    assert.deepEqual(clock.waits, [90_000], `failed request: ${broken}`);
  }
});

test('a requested wait that does not fit the remaining time ends the check', async () => {
  for (const value of ['600', '9'.repeat(400), 'Thu, 31 Dec 2026 12:00:00 GMT']) {
    const clock = virtualClock();
    const origin = liveOrigin(clock, { answer: () => refusal(429, value) });
    const proof = await check(clock, origin);
    assert.equal(proof.ok, false);
    assert.deepEqual(proof.failures, [
      'live check stopped after attempt 1 of 6: the next wait does not fit its 600-second limit',
      'listing returned 429',
    ]);
    assert.equal(origin.requests.length, 1);
    assert.deepEqual(clock.waits, []);
  }
});

test('an attempt sends nothing more once the origin asks it to slow down', async () => {
  for (const [status, retryAfter] of [[429, undefined], [503, undefined], [500, '5']]) {
    for (const [refused, sent] of [
      [LAYOUT.listing, 1],
      [LAYOUT.descriptor, 2],
      [LAYOUT.receipt, 3],
      ['page-001.html', 9],
      [LAYOUT.adapter, 16],
    ]) {
      const clock = virtualClock();
      const origin = liveOrigin(clock, {
        answer: (path) => (path === refused ? refusal(status, retryAfter) : undefined),
      });
      const proof = await check(clock, origin, { attempts: 1 });
      assert.equal(origin.requests.length, sent, `${status} for ${refused}`);
      assert.equal(proof.ok, false);
      assert.match(proof.failures.join('\n'), new RegExp(String(status)), refused);
      assert.deepEqual(clock.waits, [], 'a single attempt never waits');
    }
  }
});

test('one page that fails with a network error keeps the release unproved', async () => {
  const clock = virtualClock();
  const origin = liveOrigin(clock, {
    answer: (path) => {
      if (path === 'page-001.html') throw new TypeError('fetch failed');
    },
  });
  const proof = await check(clock, origin, { attempts: 1 });
  assert.equal(proof.ok, false);
  assert.deepEqual(proof.failures, ['origin request failed: fetch failed']);
});

test('a hidden path may ask for a wait and the next one is still checked', async () => {
  const clock = virtualClock();
  const origin = liveOrigin(clock, {
    answer: (path) => {
      if (path === LAYOUT.adapter) return refusal(404, '5');
      return path === LAYOUT.providerConfig ? { status: 200, body: '{}' } : undefined;
    },
  });
  const proof = await check(clock, origin, { attempts: 1 });
  assert.equal(proof.ok, false);
  assert.match(proof.failures.join('\n'), /vercel\.json/);
  assert.deepEqual(origin.requests.map(({ path }) => path), origin.wholeCheck);
});

test('a request may be shortened to the time left but never extended', async (t) => {
  const timeouts = [];
  t.mock.method(AbortSignal, 'timeout', (ms) => {
    timeouts.push(ms);
    return new AbortController().signal;
  });
  const fetchImpl = async (_url, { signal }) => {
    assert.ok(signal instanceof AbortSignal);
    return new Response('ok');
  };
  for (const timeoutMs of [undefined, 20_000, 580_000]) await cli.fetchUrl(ORIGIN, { timeoutMs, fetchImpl });
  assert.deepEqual(timeouts, [30_000, 20_000, 30_000]);
});

const ACTIVE = { mode: 'active', proof: 'on' };

test('the publisher gives a recorded check ten minutes and each check before a send two', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  const source = world.commitSource(world.payload, ACTIVE);
  await world.publisher().publish({ sourceRevision: source });
  world.deploy();

  // The recorded check runs out of time: the release is not live and nothing is sent.
  let clock = virtualClock();
  let costMs = 5 * MINUTE;
  let limits = [];
  const publisher = () => world.publisher({
    monotonic: clock.monotonic,
    now: clock.now,
    sleep: clock.sleep,
    proofAttempts: undefined,
    fetchUrl: async (url, { timeoutMs } = {}) => {
      if (url.endsWith(LAYOUT.listing)) limits.push(timeoutMs);
      clock.ms += costMs;
      return world.served.fetchUrl(url);
    },
  });
  const slow = await publisher().resume();
  assert.equal(slow.tip.outcome, 'verification-failed');
  assert.deepEqual(slow.tip.proof.failures, ['live check reached its 600-second limit']);
  assert.deepEqual(limits, [10 * MINUTE]);
  const [recorded] = (await world.records()).filter((record) => record.stage === 'verification-failed').slice(-1);
  assert.deepEqual(recorded.proof.failures, slow.tip.proof.failures);
  assert.deepEqual(world.dispatched, []);

  // A later run proves it, then holds the send because that check is too slow.
  clock = virtualClock();
  costMs = 20_000;
  limits = [];
  const held = await publisher().resume();
  assert.equal(held.tip.outcome, 'serving');
  assert.deepEqual(held.tip.delivery, {
    status: 'held', reason: 'release is not proved serving now: live check reached its 120-second limit',
  });
  assert.deepEqual(limits, [10 * MINUTE, 2 * MINUTE]);
  assert.deepEqual(world.dispatched, []);
});

test('the command line applies the ten-minute limit to its real requests', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  await world.publisher().publish({ sourceRevision: world.commitSource(world.payload, ACTIVE) });
  for (const [name, value] of Object.entries({ ...GIT_ENV, GITHUB_OUTPUT: '', GITHUB_STEP_SUMMARY: '' })) {
    const before = process.env[name];
    process.env[name] = value;
    t.after(() => {
      if (before === undefined) delete process.env[name];
      else process.env[name] = before;
    });
  }
  let requests = 0;
  t.mock.method(globalThis, 'fetch', async () => {
    requests += 1;
    return new Response('', { status: 429, headers: { 'Retry-After': '601' } });
  });
  // Without the limit the check would really wait, so end long waits at once.
  const { setTimeout: realSetTimeout } = globalThis;
  t.mock.method(globalThis, 'setTimeout', (run, ms, ...args) => realSetTimeout(run, ms > 60_000 ? 0 : ms, ...args));
  await cli.runCli({ argv: ['resume'], repoRoot: world.source });
  assert.equal(requests, 1);
  const last = (await world.records()).at(-1);
  assert.equal(last.stage, 'verification-failed');
  assert.match(last.proof.failures[0], /does not fit its 600-second limit/);
});
