const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const { parseInventory } = require('../kit/canonical');
const { loadSiteConfig } = require('../kit/config');
const { CompareAndSetLost, createGit } = require('../kit/git');
const { proveServing } = require('../kit/proof');
const { createPublisher } = require('../kit/publisher');
const { parseDescriptor } = require('../kit/release');
const { createStore } = require('../kit/store');
const { GIT_ENV, PAYLOAD, siteConfig, tempDir } = require('./helpers');
const { createWorld } = require('./world');

test('Effect Schema decoding rejects malformed configs, descriptors and inventories', () => {
  assert.throws(() => loadSiteConfig('not json'), /publication site configuration/);
  assert.throws(() => loadSiteConfig(siteConfig({ schema_version: 2 })), /schema_version must be 1/);
  assert.throws(() => loadSiteConfig(siteConfig({ state_branch: 'main' })), /dedicated branch name/);
  assert.throws(() => loadSiteConfig(siteConfig({ payload_builder: [] })), /payload_builder/);

  assert.throws(() => parseDescriptor('not json'), /release descriptor is malformed/);
  assert.throws(() => parseDescriptor(JSON.stringify({ schema_version: 1, release_key: 'short' })), /release descriptor is malformed/);

  assert.throws(() => parseInventory(`${'0'.repeat(64)}  ../escape\n`), /safe relative path/);
  assert.throws(() => parseInventory(`${'0'.repeat(64)}  a.txt`), /missing final newline/);
});

test('CompareAndSetLost works with instanceof and Effect Schedule retries in store', async () => {
  const err = new CompareAndSetLost('branch moved');
  assert.equal(err instanceof CompareAndSetLost, true);
  assert.equal(err instanceof Error, true);
  assert.equal(err._tag, 'CompareAndSetLost');
  assert.equal(err.message, 'branch moved');

  let attempts = 0;
  let tip = null;
  const commits = new Map();
  const fakeGit = {
    fetchBranch: () => tip,
    showFile: (rev, file) => commits.get(rev)?.get(file) || null,
    commitFiles: (files) => {
      const id = `c${attempts + 1}`;
      commits.set(id, new Map(files));
      return id;
    },
    pushBranch: (_remote, commit) => {
      attempts += 1;
      if (attempts < 3) throw new CompareAndSetLost(`race ${attempts}`);
      tip = commit;
    },
  };
  const store = createStore({
    git: fakeGit,
    remote: 'origin',
    branch: 'publication-state',
    site: 'SentryInsight',
    now: () => new Date('2026-11-10T00:00:00.000Z'),
  });
  const result = await store.append(() => [{ stage: 'released', release_key: 'a'.repeat(64) }]);
  assert.equal(attempts, 3);
  assert.equal(result.records.length, 1);

  let exhaustAttempts = 0;
  const alwaysLost = createStore({
    git: {
      ...fakeGit,
      pushBranch: () => {
        exhaustAttempts += 1;
        throw new CompareAndSetLost('always lost');
      },
    },
    remote: 'origin',
    branch: 'publication-state',
    site: 'SentryInsight',
  });
  await assert.rejects(
    alwaysLost.append(() => [{ stage: 'released' }]),
    /gave up after 8 compare-and-set attempts/,
  );
  assert.equal(exhaustAttempts, 8);
});

test('serving proof uses Effect Schedule exponential backoff with injected sleep and now', async () => {
  const delays = [];
  let calls = 0;
  const config = loadSiteConfig(siteConfig());
  const result = await proveServing({
    config,
    release: {
      releaseKey: 'a'.repeat(64),
      releaseRef: 'b'.repeat(40),
      descriptorBytes: Buffer.from('{}'),
      payloadEntries: [],
    },
    fetchUrl: async () => {
      calls += 1;
      throw new Error(`unavailable-${calls}`);
    },
    attempts: 4,
    baseDelayMs: 250,
    sleep: async (ms) => {
      delays.push(ms);
    },
    now: () => new Date('2026-11-10T12:34:56.000Z'),
  });
  assert.equal(result.ok, false);
  assert.equal(calls, 4);
  assert.deepEqual(delays, [250, 500, 1000]);
  assert.equal(result.checked_at, '2026-11-10T12:34:56.000Z');
  assert.match(result.failures[0], /unavailable-4/);
});

test('Effect.acquireRelease cleans up scratch directories on commit and rollback failures', async (t) => {
  const scratchPrefixes = (prefix) =>
    new Set(fs.readdirSync(os.tmpdir()).filter((name) => name.startsWith(prefix)));

  const beforeTree = scratchPrefixes('publication-tree-');
  const nonRepo = tempDir(t, 'not-a-git-repo-');
  const gitClient = createGit(nonRepo, { env: GIT_ENV });
  assert.throws(
    () => gitClient.commitFiles(new Map([['index.html', Buffer.from('hi')]]), { parent: null, message: 'fail' }),
    /git .* failed/,
  );
  const afterTree = scratchPrefixes('publication-tree-');
  assert.deepEqual([...afterTree].filter((name) => !beforeTree.has(name)), []);

  const beforeRollback = scratchPrefixes('publication-rollback-');
  const world = createWorld(t, { publication: { mode: 'prepare', proof: 'on' } });
  const srcA = world.commitSource(PAYLOAD, { mode: 'prepare', proof: 'on' }, 'A');
  const relA = await world.publisher().publish({ sourceRevision: srcA });
  world.deploy();
  await world.publisher().resume();
  const srcB = world.commitSource({ 'index.html': 'B\n' }, { mode: 'prepare', proof: 'on' }, 'B');
  await world.publisher().publish({ sourceRevision: srcB });
  world.deploy();
  await world.publisher().resume();

  const failingRollbackPublisher = createPublisher({
    repoRoot: world.source,
    remote: world.remote,
    config: loadSiteConfig(siteConfig({ publication: { mode: 'prepare', proof: 'on' } })),
    buildPayload: world.buildPayload,
    fetchUrl: async (url) => world.served.fetchUrl(url),
    readMainHeadPublication: async () => ({ mode: 'prepare', proof: 'on' }),
    proofAttempts: 1,
    sleep: async () => {},
    gitEnv: GIT_ENV,
    hooks: {
      beforeArtifactPush: () => {
        throw new Error('simulated push failure during rollback');
      },
    },
  });
  await assert.rejects(
    failingRollbackPublisher.rollback({ targetReleaseKey: relA.release_key, reason: 'cleanup-check' }),
    /simulated push failure during rollback/,
  );
  const afterRollback = scratchPrefixes('publication-rollback-');
  assert.deepEqual([...afterRollback].filter((name) => !beforeRollback.has(name)), []);
});

test('publication/build.mjs --check passes when esbuild is available on NODE_PATH', (t) => {
  try {
    require.resolve('esbuild');
  } catch {
    t.skip('esbuild is not installed on bare Node runtime');
    return;
  }
  const buildScript = path.join(__dirname, '..', 'build.mjs');
  const run = childProcess.spawnSync(process.execPath, [buildScript, '--check'], {
    cwd: path.join(__dirname, '..', '..'),
    env: process.env,
    encoding: 'utf8',
  });
  assert.equal(run.status, 0, run.stderr);
});
