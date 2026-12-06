const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const { createAdmission, snapshotFeedUrl } = require('../kit/admission');
const { canonicalJson, sha256 } = require('../kit/canonical');
const { loadSiteConfig } = require('../kit/config');
const { CompareAndSetLost, createGit } = require('../kit/git');
const { LAYOUT, buildDescriptor } = require('../kit/release');
const { DEFAULT_MAX_TAIL_RECORDS, createStore } = require('../kit/store');
const { GIT_ENV, git, siteConfig, tempDir } = require('./helpers');
const { createWorld } = require('./world');

const GUARD = canonicalJson({ git: { deploymentEnabled: false } });

// An in-memory branch: commitFiles writes a fresh tree, exactly like the real
// Git adapter, so anything not passed in is dropped from the next commit.
function memoryGit(initialFiles) {
  const commits = new Map([['root', new Map(initialFiles)]]);
  let tip = 'root';
  let counter = 0;
  return {
    commits,
    tip: () => tip,
    tipFiles: () => commits.get(tip),
    fetchBranch: () => tip,
    showFile: (revision, file) => commits.get(revision).get(file) || null,
    commitFiles(files) {
      counter += 1;
      const id = `c${counter}`;
      commits.set(id, new Map(files));
      return id;
    },
    pushBranch(_remote, commit) {
      tip = commit;
    },
  };
}

function state(records) {
  return Buffer.from(canonicalJson({ schema_version: 1, site: 'SentryInsight', records }));
}

function createRealGitWorld(t) {
  const root = tempDir(t, 'store-git-');
  const remote = path.join(root, 'remote.git');
  const repo = path.join(root, 'repo');
  git(root, 'init', '--quiet', '--bare', remote);
  fs.mkdirSync(repo);
  git(repo, 'init', '--quiet', '--initial-branch=main');
  git(repo, 'remote', 'add', 'origin', remote);
  fs.writeFileSync(path.join(repo, 'README.md'), 'store test\n');
  git(repo, 'add', '--all');
  git(repo, 'commit', '--quiet', '-m', 'init');
  git(repo, 'push', '--quiet', 'origin', 'HEAD:refs/heads/main');
  const gitClient = createGit(repo, { env: GIT_ENV });
  return { root, remote, repo, gitClient };
}

function treeOids(cwd, commit) {
  const lines = git(cwd, 'ls-tree', '-r', commit).split('\n').filter(Boolean);
  const oids = new Map();
  for (const line of lines) {
    const [meta, filePath] = line.split('\t');
    const [, , oid] = meta.split(' ');
    oids.set(filePath, oid);
  }
  return oids;
}

function makeClock(startIso = '2026-11-05T00:00:00.000Z') {
  let tick = 0;
  const baseMs = Date.parse(startIso);
  return () => {
    const current = new Date(baseMs + tick * 1000);
    tick += 1;
    return current;
  };
}

test('an initialized ledger keeps its hosting guard on every append', async () => {
  const records = [{ stage: 'admission_store_initialized', at: '2026-11-05T00:00:00.000Z' }];
  const gitDouble = memoryGit([['state.json', state(records)], ['vercel.json', Buffer.from(GUARD)]]);
  const store = createStore({ git: gitDouble, remote: 'origin', branch: 'publication-admission', site: 'SentryInsight' });

  await store.append(() => [{ stage: 'admitted', admission_key: 'run:1', run_id: '1' }]);

  assert.equal(gitDouble.tipFiles().get('vercel.json').toString('utf8'), GUARD);
  assert.equal(JSON.parse(gitDouble.tipFiles().get('state.json')).records.length, 2);
});

test('an uninitialized ledger stays a single state file', async () => {
  const gitDouble = memoryGit([['state.json', state([])]]);
  const store = createStore({ git: gitDouble, remote: 'origin', branch: 'publication-admission', site: 'SentryInsight' });

  await store.append(() => [{ stage: 'admitted', admission_key: 'run:1', run_id: '1' }]);

  assert.deepEqual([...gitDouble.tipFiles().keys()], ['state.json']);
});

test('an existing hosting guard is kept even without the initialization record', async () => {
  const gitDouble = memoryGit([['state.json', state([])], ['vercel.json', Buffer.from(GUARD)]]);
  const store = createStore({ git: gitDouble, remote: 'origin', branch: 'publication-admission', site: 'SentryInsight' });

  await store.append(() => [{ stage: 'admitted', admission_key: 'run:1', run_id: '1' }]);

  assert.equal(gitDouble.tipFiles().get('vercel.json').toString('utf8'), GUARD);
});

test('exports DEFAULT_MAX_TAIL_RECORDS=200 and rejects invalid maxTailRecords with StoreError', () => {
  assert.equal(DEFAULT_MAX_TAIL_RECORDS, 200);
  const gitDouble = memoryGit([['state.json', state([])]]);
  for (const invalid of [0, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY, '3']) {
    assert.throws(
      () => createStore({
        git: gitDouble,
        remote: 'origin',
        branch: 'publication-state',
        site: 'SentryInsight',
        maxTailRecords: invalid,
      }),
      (error) => error?._tag === 'StoreError' && /maxTailRecords/.test(error.message),
    );
  }
});

test('multi-segment rollover on memoryGit keeps schema_version 1 until > maxTailRecords and preserves guard', async () => {
  const gitDouble = memoryGit([['state.json', state([])]]);
  const store = createStore({
    git: gitDouble,
    remote: 'origin',
    branch: 'publication-admission',
    site: 'SentryInsight',
    now: makeClock(),
    maxTailRecords: 3,
  });

  // Record 1: initialization record; records 2..3 stay within maxTailRecords (<= 3).
  await store.append(() => [{ stage: 'admission_store_initialized', seq: 1 }]);
  await store.append(() => [{ stage: 'admitted', seq: 2 }]);
  await store.append(() => [{ stage: 'completed', seq: 3 }]);

  const atLimit = JSON.parse(gitDouble.tipFiles().get('state.json').toString('utf8'));
  assert.equal(atLimit.schema_version, 1);
  assert.equal(atLimit.records.length, 3);
  assert.deepEqual([...gitDouble.tipFiles().keys()].sort(), ['state.json', 'vercel.json']);

  // Records 4..11 trigger 3 segment rollovers (3 + 3 + 3 sealed, 2 in tail).
  for (let seq = 4; seq <= 11; seq += 1) {
    await store.append(() => [{ stage: 'event', seq }]);
  }

  const tipFiles = gitDouble.tipFiles();
  const doc = JSON.parse(tipFiles.get('state.json').toString('utf8'));
  assert.equal(doc.schema_version, 2);
  assert.equal(doc.site, 'SentryInsight');
  assert.equal(doc.segments.length, 3);
  assert.equal(doc.records.length, 2);
  assert.equal(tipFiles.get('vercel.json').toString('utf8'), GUARD);

  for (let i = 0; i < 3; i += 1) {
    const pointer = doc.segments[i];
    const expectedPath = `segments/00000${i + 1}.json`;
    assert.equal(pointer.path, expectedPath);
    assert.equal(pointer.count, 3);
    const raw = tipFiles.get(expectedPath);
    assert.ok(raw);
    assert.equal(sha256(raw), pointer.sha256);
    const segDoc = JSON.parse(raw.toString('utf8'));
    assert.equal(segDoc.schema_version, 1);
    assert.equal(segDoc.site, 'SentryInsight');
    assert.equal(segDoc.segment, i + 1);
    assert.deepEqual(segDoc.records.map((r) => r.seq), [i * 3 + 1, i * 3 + 2, i * 3 + 3]);
  }

  const replayed = await store.read();
  assert.deepEqual(replayed.records.map((r) => r.seq), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]);
  assert.equal(replayed.records[0].stage, 'admission_store_initialized');

  // Mutating returned records does not mutate stored state.
  replayed.records[0].seq = 999;
  const replayedAgain = await store.read();
  assert.equal(replayedAgain.records[0].seq, 1);

  // Opening with a larger maxTailRecords never re-chunks already-sealed segments.
  const largerStore = createStore({
    git: gitDouble,
    remote: 'origin',
    branch: 'publication-admission',
    site: 'SentryInsight',
    now: makeClock('2026-11-05T01:00:00.000Z'),
    maxTailRecords: 5,
  });
  await largerStore.append(() => [{ stage: 'event', seq: 12 }]);
  const docAfterLarger = JSON.parse(gitDouble.tipFiles().get('state.json').toString('utf8'));
  assert.deepEqual(docAfterLarger.segments, doc.segments);
  assert.deepEqual(docAfterLarger.records.map((r) => r.seq), [10, 11, 12]);
});

test('multi-segment rollover on real createGit preserves O(1) blob OIDs and hosting guard', async (t) => {
  const { remote, gitClient } = createRealGitWorld(t);
  const store = createStore({
    git: gitClient,
    remote,
    branch: 'publication-admission',
    site: 'SentryInsight',
    now: makeClock(),
    maxTailRecords: 3,
  });

  await store.append(() => [{ stage: 'admission_store_initialized', seq: 1 }]);
  await store.append(() => [{ stage: 'event', seq: 2 }]);
  await store.append(() => [{ stage: 'event', seq: 3 }]);

  const tip3 = gitClient.fetchBranch(remote, 'publication-admission');
  const oids3 = treeOids(remote, tip3);
  assert.deepEqual([...oids3.keys()].sort(), ['state.json', 'vercel.json']);
  const guardOid = oids3.get('vercel.json');
  assert.equal(JSON.parse(gitClient.showFile(tip3, 'state.json', { encoding: 'utf8' })).schema_version, 1);

  // Append 4 seals segments/000001.json (contains admission_store_initialized).
  await store.append(() => [{ stage: 'event', seq: 4 }]);
  const tip4 = gitClient.fetchBranch(remote, 'publication-admission');
  const oids4 = treeOids(remote, tip4);
  const seg1Oid = oids4.get('segments/000001.json');
  assert.ok(seg1Oid);
  assert.equal(oids4.get('vercel.json'), guardOid);

  // Appends 5..11: unchanged sealed segments and vercel.json must keep identical OIDs.
  let seg2Oid = null;
  let seg3Oid = null;
  for (let seq = 5; seq <= 11; seq += 1) {
    await store.append(() => [{ stage: 'event', seq }]);
    const tip = gitClient.fetchBranch(remote, 'publication-admission');
    const oids = treeOids(remote, tip);
    assert.equal(oids.get('vercel.json'), guardOid);
    assert.equal(oids.get('segments/000001.json'), seg1Oid);
    if (seq === 7) seg2Oid = oids.get('segments/000002.json');
    if (seq > 7) assert.equal(oids.get('segments/000002.json'), seg2Oid);
    if (seq === 10) seg3Oid = oids.get('segments/000003.json');
    if (seq > 10) assert.equal(oids.get('segments/000003.json'), seg3Oid);
  }

  const finalTip = gitClient.fetchBranch(remote, 'publication-admission');
  const doc = JSON.parse(gitClient.showFile(finalTip, 'state.json', { encoding: 'utf8' }));
  assert.equal(doc.schema_version, 2);
  assert.equal(doc.segments.length, 3);
  assert.equal(doc.records.length, 2);

  const replayed = await store.read();
  assert.equal(replayed.tip, finalTip);
  assert.deepEqual(replayed.records.map((r) => r.seq), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]);
  assert.equal(gitClient.showFile(finalTip, 'vercel.json').toString('utf8'), GUARD);
});

test('real createGit CAS retry succeeds across a segment rollover boundary in both directions', async (t) => {
  const { remote, gitClient } = createRealGitWorld(t);
  const storeA = createStore({
    git: gitClient,
    remote,
    branch: 'publication-state',
    site: 'SentryDigest',
    now: makeClock('2026-11-05T00:00:00.000Z'),
    maxTailRecords: 3,
  });
  const storeB = createStore({
    git: gitClient,
    remote,
    branch: 'publication-state',
    site: 'SentryDigest',
    now: makeClock('2026-11-05T01:00:00.000Z'),
    maxTailRecords: 3,
  });

  // Direction 1: A reads 2 records (v1), B concurrently writes record 3 (at limit),
  // A loses CAS and on retry writes record 4 which triggers v1 -> v2 rollover.
  await storeA.append(() => [{ stage: 'event', seq: 1 }, { stage: 'event', seq: 2 }]);
  let dir1Attempts = 0;
  const dir1Result = await storeA.append(async (records) => {
    dir1Attempts += 1;
    if (dir1Attempts === 1) {
      assert.equal(records.length, 2);
      await storeB.append(() => [{ stage: 'event', seq: 3 }]);
    } else {
      assert.equal(records.length, 3);
    }
    return [{ stage: 'event', seq: 4 }];
  });
  assert.equal(dir1Attempts, 2);
  assert.deepEqual(dir1Result.records.map((r) => r.seq), [1, 2, 3, 4]);

  const tipAfterDir1 = gitClient.fetchBranch(remote, 'publication-state');
  const seg1Oid = treeOids(remote, tipAfterDir1).get('segments/000001.json');
  assert.ok(seg1Oid);

  // Direction 2: tail has 3 records (seq 4, 5, 6); A reads 6 records and decides to append seq 8,
  // while B concurrently appends seq 7 (crossing maxTailRecords and sealing segments/000002.json).
  await storeA.append(() => [{ stage: 'event', seq: 5 }, { stage: 'event', seq: 6 }]);
  let dir2Attempts = 0;
  const dir2Result = await storeA.append(async (records) => {
    dir2Attempts += 1;
    if (dir2Attempts === 1) {
      assert.equal(records.length, 6);
      await storeB.append(() => [{ stage: 'event', seq: 7 }]);
    } else {
      assert.equal(records.length, 7);
    }
    return [{ stage: 'event', seq: 8 }];
  });
  assert.equal(dir2Attempts, 2);
  assert.deepEqual(dir2Result.records.map((r) => r.seq), [1, 2, 3, 4, 5, 6, 7, 8]);

  const finalTip = gitClient.fetchBranch(remote, 'publication-state');
  const finalOids = treeOids(remote, finalTip);
  assert.equal(finalOids.get('segments/000001.json'), seg1Oid);
  assert.ok(finalOids.get('segments/000002.json'));
  const doc = JSON.parse(gitClient.showFile(finalTip, 'state.json', { encoding: 'utf8' }));
  assert.equal(doc.schema_version, 2);
  assert.equal(doc.segments.length, 2);
  assert.deepEqual(doc.records.map((r) => r.seq), [7, 8]);
});

test('memoryGit CAS retry succeeds across a segment rollover boundary', async () => {
  const base = memoryGit([['state.json', state([])]]);
  let injectRace = true;
  const racingGit = {
    ...base,
    pushBranch(remote, commit, branch, expected) {
      if (expected !== base.tip()) {
        throw new CompareAndSetLost(`expected ${expected}, found ${base.tip()}`);
      }
      base.pushBranch(remote, commit, branch, expected);
    },
  };
  const storeA = createStore({
    git: racingGit,
    remote: 'origin',
    branch: 'publication-state',
    site: 'SentryInsight',
    now: makeClock('2026-11-05T00:00:00.000Z'),
    maxTailRecords: 2,
  });
  const storeB = createStore({
    git: racingGit,
    remote: 'origin',
    branch: 'publication-state',
    site: 'SentryInsight',
    now: makeClock('2026-11-05T01:00:00.000Z'),
    maxTailRecords: 2,
  });

  await storeA.append(() => [{ stage: 'event', seq: 1 }, { stage: 'event', seq: 2 }]);
  let attempts = 0;
  const result = await storeA.append(async (records) => {
    attempts += 1;
    if (injectRace) {
      injectRace = false;
      assert.equal(records.length, 2);
      // Concurrent writer pushes record 3, rolling segments/000001.json (v1 -> v2).
      await storeB.append(() => [{ stage: 'event', seq: 3 }]);
    } else {
      assert.equal(records.length, 3);
    }
    return [{ stage: 'event', seq: 4 }];
  });

  assert.equal(attempts, 2);
  assert.deepEqual(result.records.map((r) => r.seq), [1, 2, 3, 4]);
  const doc = JSON.parse(base.tipFiles().get('state.json').toString('utf8'));
  assert.equal(doc.schema_version, 2);
  assert.equal(doc.segments.length, 1);
  assert.deepEqual(doc.records.map((r) => r.seq), [3, 4]);
});

test('seamless upgrade from existing schema_version 1 branch into schema_version 2 segments', async (t) => {
  const { remote, gitClient } = createRealGitWorld(t);
  const legacyRecords = Array.from({ length: 10 }, (_, idx) => ({
    stage: idx === 0 ? 'admission_store_initialized' : 'legacy',
    seq: idx + 1,
    at: `2026-11-01T00:00:${String(idx).padStart(2, '0')}.000Z`,
  }));
  const initialCommit = gitClient.commitFiles(
    new Map([
      ['state.json', Buffer.from(canonicalJson({ schema_version: 1, site: 'SentryInsight', records: legacyRecords }))],
    ]),
    { parent: null, message: 'Seed legacy v1 state' },
  );
  gitClient.pushBranch(remote, initialCommit, 'publication-admission', null);

  const store = createStore({
    git: gitClient,
    remote,
    branch: 'publication-admission',
    site: 'SentryInsight',
    now: makeClock('2026-11-05T00:00:00.000Z'),
    maxTailRecords: 3,
  });

  const before = await store.read();
  assert.deepEqual(before.records.map((r) => r.seq), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);

  await store.append(() => [{ stage: 'post-upgrade', seq: 11 }]);

  const tip = gitClient.fetchBranch(remote, 'publication-admission');
  const doc = JSON.parse(gitClient.showFile(tip, 'state.json', { encoding: 'utf8' }));
  assert.equal(doc.schema_version, 2);
  assert.equal(doc.segments.length, 3);
  assert.deepEqual(doc.records.map((r) => r.seq), [10, 11]);
  // Even though legacy commit lacked vercel.json, admission_store_initialized rolled into segment 1
  // so the hosting guard is synthesized.
  assert.equal(gitClient.showFile(tip, 'vercel.json').toString('utf8'), GUARD);

  const after = await store.read();
  assert.deepEqual(after.records.map((r) => r.seq), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]);
});

test('fail-closed StoreError on corrupted segment sha256, missing file, count/site/index mismatch (memoryGit & real Git)', async (t) => {
  const validSegObj = {
    schema_version: 1,
    site: 'SentryInsight',
    segment: 1,
    records: [{ stage: 'event', seq: 1 }, { stage: 'event', seq: 2 }],
  };
  const validSegBytes = Buffer.from(canonicalJson(validSegObj));
  const validSegSha = sha256(validSegBytes);

  function v2Doc(segments, records = [{ stage: 'event', seq: 3 }]) {
    return Buffer.from(canonicalJson({
      schema_version: 2,
      site: 'SentryInsight',
      segments,
      records,
    }));
  }

  const cases = [
    {
      name: 'corrupted segment sha256',
      files: [
        ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: validSegSha }])],
        ['segments/000001.json', Buffer.from(`${validSegBytes.toString('utf8')} `)],
      ],
      pattern: /sha256 mismatch/,
    },
    {
      name: 'missing segment file',
      files: [
        ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: validSegSha }])],
      ],
      pattern: /missing segment/,
    },
    {
      name: 'tampered record count',
      files: (() => {
        const tampered = Buffer.from(canonicalJson({ ...validSegObj, records: [{ stage: 'event', seq: 1 }] }));
        return [
          ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: sha256(tampered) }])],
          ['segments/000001.json', tampered],
        ];
      })(),
      pattern: /record count/,
    },
    {
      name: 'wrong site in segment file',
      files: (() => {
        const wrongSite = Buffer.from(canonicalJson({ ...validSegObj, site: 'GRCInsight' }));
        return [
          ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: sha256(wrongSite) }])],
          ['segments/000001.json', wrongSite],
        ];
      })(),
      pattern: /does not hold SentryInsight/,
    },
    {
      name: 'wrong segment index inside segment file',
      files: (() => {
        const wrongIndex = Buffer.from(canonicalJson({ ...validSegObj, segment: 2 }));
        return [
          ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: sha256(wrongIndex) }])],
          ['segments/000001.json', wrongIndex],
        ];
      })(),
      pattern: /segment number/,
    },
    {
      name: 'non-sequential segment path in state.json',
      files: [
        ['state.json', v2Doc([{ path: 'segments/000002.json', count: 2, sha256: validSegSha }])],
        ['segments/000002.json', validSegBytes],
      ],
      pattern: /unexpected path/,
    },
    {
      name: 'invalid JSON in segment file',
      files: (() => {
        const garbage = Buffer.from('{not valid json');
        return [
          ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: sha256(garbage) }])],
          ['segments/000001.json', garbage],
        ];
      })(),
      pattern: /not valid JSON/,
    },
    {
      name: 'segment schema mismatch',
      files: (() => {
        const badSchema = Buffer.from(canonicalJson({ ...validSegObj, schema_version: 99 }));
        return [
          ['state.json', v2Doc([{ path: 'segments/000001.json', count: 2, sha256: sha256(badSchema) }])],
          ['segments/000001.json', badSchema],
        ];
      })(),
      pattern: /segment schema/,
    },
  ];

  // Verify every failure mode on memoryGit (showFile path) AND real createGit (listTree + readBlobs path).
  const { remote, gitClient } = createRealGitWorld(t);

  for (let idx = 0; idx < cases.length; idx += 1) {
    const testCase = cases[idx];

    const memStore = createStore({
      git: memoryGit(testCase.files),
      remote: 'origin',
      branch: 'publication-state',
      site: 'SentryInsight',
    });
    await assert.rejects(
      memStore.read(),
      (error) => error?._tag === 'StoreError' && testCase.pattern.test(error.message),
      `memoryGit should fail closed on ${testCase.name}`,
    );

    const branchName = `corrupt-case-${idx}`;
    const commit = gitClient.commitFiles(new Map(testCase.files), {
      parent: null,
      message: `seed ${testCase.name}`,
    });
    gitClient.pushBranch(remote, commit, branchName, null);
    const realStore = createStore({
      git: gitClient,
      remote,
      branch: branchName,
      site: 'SentryInsight',
    });
    await assert.rejects(
      realStore.read(),
      (error) => error?._tag === 'StoreError' && testCase.pattern.test(error.message),
      `real createGit should fail closed on ${testCase.name}`,
    );
  }
});

test('publisher rollback and lastDelivered work end-to-end when serving and sent records live in segments/000001.json', async (t) => {
  const ACTIVE = { mode: 'active', proof: 'on' };
  const world = createWorld(t, { publication: ACTIVE });

  // Publish release 1, deploy, and prove serving + delivery.
  const src1 = world.commitSource(world.payload, ACTIVE, 'release 1');
  const pub1 = await world.publisher().publish({ sourceRevision: src1 });
  assert.equal(pub1.outcome, 'verification-failed');
  world.deploy();
  const resumed1 = await world.publisher().resume();
  assert.equal(resumed1.tip.outcome, 'serving');
  assert.equal(world.dispatched.length, 2);

  // Force existing publication-state records (including r1's serving & sent records) into segments/000001.json.
  const gitClient = createGit(world.source, { env: GIT_ENV });
  const compactor = createStore({
    git: gitClient,
    remote: world.remote,
    branch: 'publication-state',
    site: 'SentryDigest',
    maxTailRecords: 3,
  });
  await compactor.append(() => [{ stage: 'segment-marker', note: 'rollover' }]);

  const stateTipAfterRollover = world.remoteTip('publication-state');
  const stateDoc = JSON.parse(git(world.remote, 'show', `${stateTipAfterRollover}:state.json`));
  assert.equal(stateDoc.schema_version, 2);
  assert.ok(stateDoc.segments.length >= 1);
  // Confirm r1's serving record lives in segments/000001.json, not in state.json tail.
  const seg1 = JSON.parse(git(world.remote, 'show', `${stateTipAfterRollover}:segments/000001.json`));
  assert.ok(seg1.records.some((r) => r.stage === 'serving' && r.release_key === pub1.release_key));
  assert.ok(!stateDoc.records.some((r) => r.stage === 'serving' && r.release_key === pub1.release_key));

  // Verify lastDelivered deduplicates across sealed segments: new HTML change with identical news-data.json.
  const src1SameNews = world.commitSource(
    { ...world.payload, 'index.html': '<!doctype html><title>SentryDigest v1b</title>\n' },
    ACTIVE,
    'release 1b same digest content',
  );
  const pub1b = await world.publisher().publish({ sourceRevision: src1SameNews });
  assert.equal(pub1b.outcome, 'verification-failed');
  world.deploy();
  const resumed1b = await world.publisher().resume();
  assert.equal(resumed1b.tip.outcome, 'serving');
  assert.equal(world.dispatched.length, 2, 'consumers must stay ineligible via lastDelivered from sealed segment');
  const recordsAfter1b = await world.records();
  assert.equal(
    recordsAfter1b.filter((r) => r.stage === 'delivery' && r.release_key === pub1b.release_key && r.status === 'ineligible').length,
    2,
  );

  // Publish release 2 with new content, prove serving, then rollback to release 1 (whose serving record is in segment 1).
  const src2 = world.commitSource(
    { ...world.payload, 'news-data.json': '[{"title":"Release 2"}]\n' },
    ACTIVE,
    'release 2',
  );
  const pub2 = await world.publisher().publish({ sourceRevision: src2 });
  assert.equal(pub2.outcome, 'verification-failed');
  world.deploy();
  const resumed2 = await world.publisher().resume();
  assert.equal(resumed2.tip.outcome, 'serving');
  assert.equal(world.dispatched.length, 4);

  const rolled = await world.publisher().rollback({
    targetReleaseKey: pub1.release_key,
    reason: 'revert to r1 from sealed segment',
  });
  assert.equal(rolled.outcome, 'verification-failed');
  const rbDescriptor = world.readDescriptor(rolled.release_ref);
  assert.equal(rbDescriptor.kind, 'rollback');
  assert.equal(rbDescriptor.rollback_of, pub1.release_key);
  world.deploy();
  assert.equal((await world.publisher().resume()).tip.outcome, 'serving');
});

test('admission guardUncertain and digest_content_digest deduplication work across sealed segments', async (t) => {
  const { remote, repo, gitClient } = createRealGitWorld(t);
  const DIGEST_ORIGIN = 'https://sentrydigest.ricomanifesto.com/';
  const DIGEST_CONFIG = loadSiteConfig(siteConfig());

  function buildDigestRelease({ releaseRef, sourceRevision, feedText, newsText }) {
    const feed = Buffer.from(feedText);
    const contentIdentity = {
      digest_content_digest: sha256(newsText),
      feed_sha256: sha256(feed),
      news_data_sha256: sha256(newsText),
      newest_issue_date: '2026-01-02',
    };
    const built = buildDescriptor({
      config: DIGEST_CONFIG,
      kind: 'release',
      sourceRevision,
      sourceCommittedAt: '2026-01-02T00:00:00.000Z',
      publicationMode: { mode: 'active', proof: 'on' },
      payloadEntries: [
        { path: 'feed.xml', sha256: sha256(feed), bytes: feed.length },
        { path: 'news-data.json', sha256: sha256(newsText), bytes: Buffer.byteLength(newsText) },
      ],
      contentIdentity,
    });
    const receipt = Buffer.from(canonicalJson({
      schema_version: 1,
      repository: 'ricomanifesto/SentryDigest',
      git_ref: 'vercel-production',
      git_commit_sha: releaseRef,
      environment: 'production',
      production_host: 'sentrydigest.ricomanifesto.com',
      release_key: built.releaseKey,
    }));
    const event = {
      schema: 'sentrydigest-release/v1',
      site: 'SentryDigest',
      release_key: built.releaseKey,
      release_ref: releaseRef,
      source_revision: sourceRevision,
      payload_digest: built.payloadDigest,
      digest_content_digest: contentIdentity.digest_content_digest,
      feed_sha256: contentIdentity.feed_sha256,
      news_data_sha256: contentIdentity.news_data_sha256,
    };
    return { event, descriptorBytes: built.bytes, receipt, feed };
  }

  const newsA = '[{"link":"https://example.com/a","title":"A"}]\n';
  const newsB = '[{"link":"https://example.com/b","title":"B"}]\n';
  const r1 = buildDigestRelease({
    releaseRef: '1'.repeat(40),
    sourceRevision: 'a'.repeat(40),
    feedText: '<rss>1</rss>\n',
    newsText: newsA,
  });
  const r2SameNews = buildDigestRelease({
    releaseRef: '2'.repeat(40),
    sourceRevision: 'b'.repeat(40),
    feedText: '<rss>2</rss>\n',
    newsText: newsA,
  });
  const r3NewNews = buildDigestRelease({
    releaseRef: '3'.repeat(40),
    sourceRevision: 'c'.repeat(40),
    feedText: '<rss>3</rss>\n',
    newsText: newsB,
  });

  let serving = r1;
  const snapshots = new Map([
    [snapshotFeedUrl(r1.event.release_ref), r1.feed],
    [snapshotFeedUrl(r2SameNews.event.release_ref), r2SameNews.feed],
    [snapshotFeedUrl(r3NewNews.event.release_ref), r3NewNews.feed],
  ]);
  const fetchUrl = async (url) => {
    if (url === `${DIGEST_ORIGIN}${LAYOUT.descriptor}`) {
      return { status: 200, headers: new Map(), body: serving.descriptorBytes };
    }
    if (url === `${DIGEST_ORIGIN}${LAYOUT.receipt}`) {
      return { status: 200, headers: new Map(), body: serving.receipt };
    }
    if (snapshots.has(url)) {
      return { status: 200, headers: new Map(), body: snapshots.get(url) };
    }
    return { status: 404, headers: new Map(), body: Buffer.from('404') };
  };

  const consumerConfig = loadSiteConfig(siteConfig({
    site: 'SentryInsight',
    repository: 'ricomanifesto/SentryInsight',
    consumers: undefined,
  }));
  const admission = createAdmission({
    repoRoot: repo,
    remote,
    config: consumerConfig,
    consumer: 'SentryInsight',
    fetchUrl,
    bindingAttempts: 1,
    sleep: async () => {},
    gitEnv: GIT_ENV,
  });

  // Complete r1 (published).
  const first = await admission.admit({ eventName: 'repository_dispatch', runId: '100', payload: r1.event });
  assert.equal(first.decision, 'admitted');
  await admission.invoked({ admissionKey: first.admission_key, runId: '100' });
  await admission.complete({ admissionKey: first.admission_key, runId: '100', outcome: 'published' });

  // Roll r1's admitted/invoked/completed records into sealed segments.
  const compactor = createStore({
    git: gitClient,
    remote,
    branch: 'publication-admission',
    site: 'SentryInsight',
    maxTailRecords: 2,
  });
  await compactor.append(() => [{ stage: 'marker', seq: 1 }, { stage: 'marker', seq: 2 }]);
  const tip1 = gitClient.fetchBranch(remote, 'publication-admission');
  const doc1 = JSON.parse(gitClient.showFile(tip1, 'state.json', { encoding: 'utf8' }));
  assert.equal(doc1.schema_version, 2);
  assert.ok(!doc1.records.some((r) => r.stage === 'completed'));

  // r2 has identical digest_content_digest -> deduplicated against r1 in sealed segment!
  serving = r2SameNews;
  const dup = await admission.admit({ eventName: 'repository_dispatch', runId: '101', payload: r2SameNews.event });
  assert.equal(dup.decision, 'skipped-duplicate-content');

  // Admit + invoke r3 without completing, then roll r3's invoked record into a sealed segment.
  serving = r3NewNews;
  const third = await admission.admit({ eventName: 'repository_dispatch', runId: '102', payload: r3NewNews.event });
  assert.equal(third.decision, 'admitted');
  await admission.invoked({ admissionKey: third.admission_key, runId: '102' });
  await compactor.append(() => [{ stage: 'marker', seq: 3 }, { stage: 'marker', seq: 4 }]);
  const tip2 = gitClient.fetchBranch(remote, 'publication-admission');
  const doc2 = JSON.parse(gitClient.showFile(tip2, 'state.json', { encoding: 'utf8' }));
  assert.equal(doc2.schema_version, 2);
  assert.ok(!doc2.records.some((r) => r.stage === 'invoked' && r.admission_key === third.admission_key));

  // guardUncertain must find r3's invoked record in the sealed segment and block new runs.
  const blocked = await admission.admit({ eventName: 'schedule', runId: '103' });
  assert.equal(blocked.decision, 'uncertain');
  assert.equal(blocked.uncertain_key, third.admission_key);
});
