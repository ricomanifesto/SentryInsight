const assert = require('node:assert/strict');
const test = require('node:test');

const { inventoryDigest, inventoryOfDir } = require('../kit/canonical');
const { foldReleaseStatus } = require('../kit/publisher');
const { LAYOUT } = require('../kit/release');
const { git } = require('./helpers');
const { createWorld } = require('./world');

const OFF = { mode: 'prepare', proof: 'off' };
const ON = { mode: 'prepare', proof: 'on' };
const DISABLED = { mode: 'disabled', proof: 'off' };

function stages(records, releaseKey) {
  return records.filter((record) => record.release_key === releaseKey).map((record) => record.stage);
}

test('disabled publication validates and builds but writes no branch', async (t) => {
  const world = createWorld(t, { publication: DISABLED });
  const source = world.commitSource(world.payload, DISABLED);
  const result = await world.publisher().publish({ sourceRevision: source });

  assert.equal(result.outcome, 'disabled');
  assert.match(result.release_key, /^[0-9a-f]{64}$/);
  assert.equal(world.remoteTip('vercel-production'), null);
  assert.equal(world.remoteTip('publication-state'), null);

  world.failBuild = 'validation failed: feed.xml is not well-formed XML';
  await assert.rejects(world.publisher().publish({ sourceRevision: source }), /not well-formed XML/);
});

function remoteState(world) {
  return {
    artifact: world.remoteTip('vercel-production'),
    state: world.remoteTip('publication-state'),
    dispatches: world.dispatched.length,
  };
}

test('disabled publication leaves an unverified release untouched even if the new build fails', async (t) => {
  const world = createWorld(t, { publication: DISABLED });
  const prior = world.commitSource(world.payload, ON);
  const release = await world.publisher().publish({ sourceRevision: prior });
  assert.equal(release.outcome, 'verification-failed');
  const source = world.commitSource({ 'index.html': 'Local preview' }, DISABLED);
  const before = remoteState(world);
  assert.ok(before.artifact && before.state);

  world.failBuild = 'validation failed: malformed feed';
  await assert.rejects(world.publisher().publish({ sourceRevision: source }), /malformed feed/);
  assert.deepEqual(remoteState(world), before);

  world.failBuild = null;
  const result = await world.publisher().publish({ sourceRevision: source });
  assert.equal(result.outcome, 'disabled');
  assert.match(result.payload_digest, /^[0-9a-f]{64}$/);
  assert.deepEqual(remoteState(world), before);
});

test('a pre-boundary release advances the branch with the exact tree and is not proved', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  const result = await world.publisher().publish({ sourceRevision: source });

  assert.equal(result.outcome, 'released');
  const tip = world.remoteTip('vercel-production');
  assert.equal(result.release_ref, tip);
  const descriptor = world.readDescriptor(tip);
  assert.equal(descriptor.source_revision, source);
  assert.deepEqual(descriptor.publication_mode, OFF);
  assert.equal(descriptor.release_key, result.release_key);

  const files = git(world.remote, 'ls-tree', '-r', '--name-only', tip).split('\n').sort();
  assert.deepEqual(files, [
    LAYOUT.adapter, LAYOUT.descriptor,
    ...Object.keys(world.payload).map((p) => `${LAYOUT.payloadPrefix}${p}`),
    LAYOUT.providerConfig,
  ].sort());
  const message = git(world.remote, 'log', '-1', '--format=%B', tip);
  assert.match(message, new RegExp(`Release-Key: ${result.release_key}`));
  assert.match(message, new RegExp(`Source-Revision: ${source}`));
  assert.match(message, /Payload-Digest: [0-9a-f]{64}/);
  assert.match(message, /Tree-Digest: [0-9a-f]{64}/);
  assert.deepEqual(stages(await world.records(), result.release_key), ['released']);
  assert.equal(world.served, null);
});

test('rebuilding the same source is a no-op that resumes, with an identical descriptor', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  const first = await world.publisher().publish({ sourceRevision: source });
  const descriptorBytes = git(world.remote, 'show', `${first.release_ref}:${LAYOUT.descriptor}`);
  const second = await world.publisher().publish({ sourceRevision: source });

  assert.equal(second.outcome, 'no-op');
  assert.equal(second.release_key, first.release_key);
  assert.equal(world.branchCommits('vercel-production').length, 1);
  assert.equal(git(world.remote, 'show', `${first.release_ref}:${LAYOUT.descriptor}`), descriptorBytes);
});

test('a crash after the push and before the state record adopts the tip without a second commit', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  world.hooks.afterArtifactPush = () => { throw new Error('crashed after push'); };
  await assert.rejects(world.publisher().publish({ sourceRevision: source }), /crashed after push/);
  const tip = world.remoteTip('vercel-production');
  assert.ok(tip);
  assert.deepEqual(await world.records(), []);

  delete world.hooks.afterArtifactPush;
  const resumed = await world.publisher().publish({ sourceRevision: source });
  assert.equal(resumed.outcome, 'no-op');
  assert.equal(world.remoteTip('vercel-production'), tip);
  const released = (await world.records()).filter((record) => record.stage === 'released');
  assert.equal(released.length, 1);
  assert.equal(released[0].release_ref, tip);
  assert.equal(released[0].recovered, true);
});

test('a crash before the push rebuilds the same release key', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  world.hooks.beforeArtifactPush = () => { throw new Error('crashed before push'); };
  await assert.rejects(world.publisher().publish({ sourceRevision: source }), /crashed before push/);
  assert.equal(world.remoteTip('vercel-production'), null);
  const records = await world.records();
  assert.ok(records.every((record) => record.stage !== 'released'));
  delete world.hooks.beforeArtifactPush;
  const first = await world.publisher().publish({ sourceRevision: source });
  assert.equal(first.outcome, 'released');
  const rebuilt = await world.publisher().publish({ sourceRevision: source });
  assert.equal(rebuilt.release_key, first.release_key);
  assert.equal(rebuilt.outcome, 'no-op');
});

test('the proof boundary freezes the tip until the boundary release is proved', async (t) => {
  const world = createWorld(t);
  const preBoundary = world.commitSource(world.payload, OFF);
  await world.publisher().publish({ sourceRevision: preBoundary });

  const boundarySource = world.commitSource({ 'index.html': '<!doctype html><title>B0</title>\n' }, ON, 'proof on');
  const boundary = await world.publisher().publish({ sourceRevision: boundarySource });
  assert.equal(boundary.outcome, 'verification-failed');
  const b0 = world.remoteTip('vercel-production');
  assert.equal(world.readDescriptor(b0).publication_mode.proof, 'on');

  const later = world.commitSource({ 'index.html': '<!doctype html><title>C</title>\n' }, ON, 'later');
  const held = await world.publisher().publish({ sourceRevision: later });
  assert.equal(held.outcome, 'held');
  assert.equal(world.remoteTip('vercel-production'), b0);

  // The operator connects; only the boundary tip is ever built.
  world.deploy(b0);
  const newest = world.commitSource({ 'index.html': '<!doctype html><title>D</title>\n' }, ON, 'newest');
  const advanced = await world.publisher().publish({ sourceRevision: newest });
  assert.equal(stages(await world.records(), boundary.release_key).at(-1), 'serving');
  assert.equal(advanced.outcome, 'verification-failed');
  assert.notEqual(world.remoteTip('vercel-production'), b0);
  assert.equal(world.readDescriptor(world.remoteTip('vercel-production')).source_revision, newest);

  world.deploy();
  const proved = await world.publisher().resume();
  assert.equal(proved.tip.outcome, 'serving');
  assert.equal(proved.tip.proof.ok, true);
  assert.match(proved.tip.proof.served_digest, /^[0-9a-f]{64}$/);
});

test('an operator failure attestation is terminal and a missing attestation stays held', async (t) => {
  const world = createWorld(t);
  const first = world.commitSource(world.payload, ON);
  const a = await world.publisher().publish({ sourceRevision: first });
  assert.equal(a.outcome, 'verification-failed');
  const second = world.commitSource({ 'index.html': 'B\n' }, ON, 'B');
  assert.equal((await world.publisher().publish({ sourceRevision: second })).outcome, 'held');

  await assert.rejects(world.publisher().resolve({ releaseKey: 'f'.repeat(64), attestation: 'x' }), /not the artifact tip/);
  await assert.rejects(world.publisher().resolve({ releaseKey: a.release_key, attestation: '' }), /attestation/);
  await world.publisher().resolve({ releaseKey: a.release_key, attestation: 'provider build failed for this commit' });
  const advanced = await world.publisher().publish({ sourceRevision: second });
  assert.equal(advanced.outcome, 'verification-failed');
  assert.equal(world.readDescriptor(world.remoteTip('vercel-production')).source_revision, second);
});

test('an older source is superseded and proof-off cannot reopen after the boundary', async (t) => {
  const world = createWorld(t);
  const older = world.commitSource(world.payload, ON);
  const newer = world.commitSource({ 'index.html': 'newer\n' }, ON, 'newer');
  await world.publisher().publish({ sourceRevision: newer });
  world.deploy();
  await world.publisher().resume();

  const stale = await world.publisher().publish({ sourceRevision: older });
  assert.equal(stale.outcome, 'superseded');
  assert.equal(world.branchCommits('vercel-production').length, 1);

  const reopened = world.commitSource({ 'index.html': 'proof off again\n' }, OFF, 'proof off');
  const refused = await world.publisher().publish({ sourceRevision: reopened });
  assert.equal(refused.outcome, 'rejected');
  assert.match(refused.reason, /proof boundary/);
  assert.equal(world.branchCommits('vercel-production').length, 1);
});

test('a failed validation or build preserves the last proved release', async (t) => {
  const world = createWorld(t);
  const good = world.commitSource(world.payload, ON);
  await world.publisher().publish({ sourceRevision: good });
  world.deploy();
  await world.publisher().resume();
  const tip = world.remoteTip('vercel-production');

  const bad = world.commitSource({ 'feed.xml': '<rss>' }, ON, 'bad');
  world.failBuild = 'feed.xml is not well-formed XML';
  const result = await world.publisher().publish({ sourceRevision: bad });
  assert.equal(result.outcome, 'rejected');
  assert.match(result.reason, /not well-formed XML/);
  assert.equal(world.remoteTip('vercel-production'), tip);
  const records = await world.records();
  assert.ok(records.some((record) => record.stage === 'rejected' && record.source_revision === bad));
});

test('rollback republishes a proved payload with truthful source and refuses pre-boundary targets', async (t) => {
  const world = createWorld(t);
  const pre = world.commitSource(world.payload, OFF);
  const preRelease = await world.publisher().publish({ sourceRevision: pre });
  const first = world.commitSource({ 'index.html': 'first\n' }, ON, 'first');
  const firstRelease = await world.publisher().publish({ sourceRevision: first });
  world.deploy();
  await world.publisher().resume();
  const second = world.commitSource({ 'index.html': 'second\n' }, ON, 'second');
  await world.publisher().publish({ sourceRevision: second });
  world.deploy();
  await world.publisher().resume();

  await assert.rejects(world.publisher().rollback({ targetReleaseKey: preRelease.release_key, reason: 'test' }), /pre-boundary/);
  const rolled = await world.publisher().rollback({ targetReleaseKey: firstRelease.release_key, reason: 'operator request' });
  const descriptor = world.readDescriptor(world.remoteTip('vercel-production'));
  assert.equal(descriptor.kind, 'rollback');
  assert.equal(descriptor.rollback_of, firstRelease.release_key);
  assert.equal(descriptor.source_revision, first);
  assert.equal(descriptor.payload_digest, world.readDescriptor(firstRelease.release_ref).payload_digest);
  assert.equal(rolled.outcome, 'verification-failed');
  world.deploy();
  assert.equal((await world.publisher().resume()).tip.outcome, 'serving');
});

async function provedRelease(world, files, message) {
  const source = world.commitSource(files, ON, message);
  const result = await world.publisher().publish({ sourceRevision: source });
  world.deploy();
  await world.publisher().resume();
  return { source, ...result };
}

test('a repeated rollback request is idempotent and writes no second commit', async (t) => {
  const world = createWorld(t);
  const a = await provedRelease(world, world.payload, 'A');
  await provedRelease(world, { 'index.html': 'B\n' }, 'B');
  const rolled = await world.publisher().rollback({ targetReleaseKey: a.release_key, reason: 'operator request' });
  world.deploy();
  assert.equal((await world.publisher().resume()).tip.outcome, 'serving');
  const tip = world.remoteTip('vercel-production');

  const repeated = await world.publisher().rollback({ targetReleaseKey: a.release_key, reason: 'operator request' });
  assert.equal(repeated.outcome, 'no-op');
  assert.equal(repeated.release_key, rolled.release_key);
  assert.equal(world.remoteTip('vercel-production'), tip);
});

test('proof belongs to the exact artifact commit, so a later rollback with the same key is proved again', async (t) => {
  const world = createWorld(t);
  const a = await provedRelease(world, world.payload, 'A');
  await provedRelease(world, { 'index.html': 'B\n' }, 'B');
  const firstRollback = await world.publisher().rollback({ targetReleaseKey: a.release_key, reason: 'operator' });
  world.deploy();
  await world.publisher().resume();
  await provedRelease(world, { 'index.html': 'C\n' }, 'C');

  // Rolling back to A again after C writes a new commit with the same
  // release key; the earlier rollback commit's proof does not carry over.
  const secondRollback = await world.publisher().rollback({ targetReleaseKey: a.release_key, reason: 'operator' });
  assert.equal(secondRollback.release_key, firstRollback.release_key);
  assert.notEqual(secondRollback.release_ref, firstRollback.release_ref);
  assert.equal(secondRollback.outcome, 'verification-failed');
  const unproved = world.remoteTip('vercel-production');
  assert.equal((await world.publisher().resume()).tip.outcome, 'verification-failed');

  const d = world.commitSource({ 'index.html': 'D\n' }, ON, 'D');
  const held = await world.publisher().publish({ sourceRevision: d });
  assert.equal(held.outcome, 'held');
  assert.equal(world.remoteTip('vercel-production'), unproved);

  world.deploy();
  assert.equal((await world.publisher().resume()).tip.outcome, 'serving');
  assert.equal((await world.publisher().publish({ sourceRevision: d })).outcome, 'verification-failed');
  assert.notEqual(world.remoteTip('vercel-production'), unproved);
});

test('rollback refuses a target that was never proved serving', async (t) => {
  const world = createWorld(t);
  const a = world.commitSource(world.payload, ON, 'A');
  const releaseA = await world.publisher().publish({ sourceRevision: a });
  await world.publisher().resolve({ releaseKey: releaseA.release_key, attestation: 'provider build failed' });
  await provedRelease(world, { 'index.html': 'B\n' }, 'B');
  const tip = world.remoteTip('vercel-production');

  await assert.rejects(
    world.publisher().rollback({ targetReleaseKey: releaseA.release_key, reason: 'operator' }),
    /never proved serving/,
  );
  assert.equal(world.remoteTip('vercel-production'), tip);
});

test('an alias that regresses to an attested failure is repaired by a rollback release', async (t) => {
  const world = createWorld(t);
  const a = world.commitSource(world.payload, ON);
  const releaseA = await world.publisher().publish({ sourceRevision: a });
  const commitA = world.remoteTip('vercel-production');
  await world.publisher().resolve({ releaseKey: releaseA.release_key, attestation: 'provider reported failure' });
  const b = world.commitSource({ 'index.html': 'B\n' }, ON, 'B');
  const releaseB = await world.publisher().publish({ sourceRevision: b });
  world.deploy();
  await world.publisher().resume();
  assert.equal(stages(await world.records(), releaseB.release_key).at(-1), 'serving');

  world.deploy(commitA);
  const disabled = world.commitSource({ 'index.html': 'Preview' }, DISABLED);
  const before = remoteState(world);
  const preview = await world.publisher().publish({ sourceRevision: disabled });
  assert.equal(preview.outcome, 'disabled');
  assert.deepEqual(remoteState(world), before);

  // Explicit recovery remains available to an operator.
  const repaired = await world.publisher().resume();
  assert.equal(repaired.tip.outcome, 'alias-regressed');
  const descriptor = world.readDescriptor(world.remoteTip('vercel-production'));
  assert.equal(descriptor.kind, 'rollback');
  assert.equal(descriptor.rollback_of, releaseB.release_key);
  assert.equal(descriptor.payload_digest, world.readDescriptor(releaseB.release_ref).payload_digest);
});

test('a lost compare-and-set on the artifact branch re-reads instead of overwriting', async (t) => {
  const world = createWorld(t);
  const base = world.commitSource(world.payload, OFF);
  await world.publisher().publish({ sourceRevision: base });
  const mine = world.commitSource({ 'index.html': 'mine\n' }, OFF, 'mine');
  const theirs = world.commitSource({ 'index.html': 'theirs\n' }, OFF, 'theirs');
  let raced = false;
  world.hooks.beforeArtifactPush = async () => {
    if (raced) return;
    raced = true;
    delete world.hooks.beforeArtifactPush;
    await world.publisher({ hooks: {} }).publish({ sourceRevision: theirs });
  };
  const result = await world.publisher().publish({ sourceRevision: mine });
  assert.equal(result.outcome, 'superseded');
  assert.equal(world.readDescriptor(world.remoteTip('vercel-production')).source_revision, theirs);
  assert.equal(world.branchCommits('vercel-production').length, 2);
});

test('payload digest in the descriptor equals the canonical inventory of the built payload', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  const built = await world.buildPayload({ sourceRevision: source });
  const result = await world.publisher().publish({ sourceRevision: source });
  const descriptor = world.readDescriptor(result.release_ref);
  assert.equal(descriptor.payload_digest, inventoryDigest(inventoryOfDir(built.payloadDir)));
  assert.equal(descriptor.payload_file_count, Object.keys(world.payload).length);
});

test('foldReleaseStatus applies chronological transitions so verification-failed is not shadowed by an earlier serving record', () => {
  const commit = 'a'.repeat(40);
  const otherCommit = 'b'.repeat(40);
  const rec = (stage, releaseRef = commit) => ({ stage, release_ref: releaseRef });

  assert.equal(foldReleaseStatus([], commit), 'unrecorded');
  assert.equal(foldReleaseStatus([rec('released'), rec('serving')], commit), 'serving');
  assert.equal(
    foldReleaseStatus([rec('released'), rec('serving'), rec('verification-failed')], commit),
    'verification-failed',
  );
  assert.equal(
    foldReleaseStatus([rec('released'), rec('serving'), rec('verification-failed'), rec('serving')], commit),
    'serving',
  );
  // A recovered released record never clobbers serving, verification-failed, alias-regressed or failed-attested.
  assert.equal(foldReleaseStatus([rec('serving'), rec('released')], commit), 'serving');
  assert.equal(foldReleaseStatus([rec('verification-failed'), rec('released')], commit), 'verification-failed');
  // alias-regressed cannot be cleared by serving or verification-failed on the same commit.
  assert.equal(
    foldReleaseStatus([rec('released'), rec('serving'), rec('alias-regressed'), rec('serving')], commit),
    'alias-regressed',
  );
  assert.equal(
    foldReleaseStatus([rec('released'), rec('serving'), rec('alias-regressed'), rec('verification-failed')], commit),
    'alias-regressed',
  );
  // failed-attested is absorbing and ignores records for other commits or non-release stages.
  assert.equal(
    foldReleaseStatus([
      rec('released'),
      rec('failed-attested'),
      rec('serving'),
      rec('alias-regressed'),
      rec('serving', otherCommit),
      { stage: 'delivery', release_ref: commit },
    ], commit),
    'failed-attested',
  );
});

test('resolve re-evaluates release status inside CAS so a concurrent serving proof blocks failed-attested', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, ON);
  const release = await world.publisher().publish({ sourceRevision: source });
  assert.equal(release.outcome, 'verification-failed');

  world.deploy();
  const hooks = {};
  hooks.beforeResolve = async () => {
    delete hooks.beforeResolve;
    const resumed = await world.publisher({ hooks: {} }).resume();
    assert.equal(resumed.tip.outcome, 'serving');
  };

  await assert.rejects(
    world.publisher({ hooks }).resolve({
      releaseKey: release.release_key,
      attestation: 'stale operator failure attestation',
    }),
    /is serving; only an unproved tip can be attested as failed/,
  );

  const records = await world.records();
  assert.equal(stages(records, release.release_key).at(-1), 'serving');
  assert.ok(!records.some((r) => r.release_key === release.release_key && r.stage === 'failed-attested'));
});

test('an alias-regressed tip repairs via rollback even when the origin probe fails on retry and never dispatches consumers', async (t) => {
  const ACTIVE = { mode: 'active', proof: 'on' };
  for (const [label, failingFetch] of [
    ['network error', async () => { throw new Error('ECONNRESET'); }],
    ['HTTP 503', async () => ({ status: 503, headers: new Map(), body: Buffer.from('Service Unavailable') })],
  ]) {
    await t.test(label, async (sub) => {
      const world = createWorld(sub, { publication: ACTIVE });
      const a = world.commitSource(world.payload, ACTIVE, 'A');
      const releaseA = await world.publisher().publish({ sourceRevision: a });
      const commitA = world.remoteTip('vercel-production');
      await world.publisher().resolve({ releaseKey: releaseA.release_key, attestation: 'provider build failed' });

      const b = world.commitSource({ 'news-data.json': '[{"id":"b"}]\n' }, ACTIVE, 'B');
      const releaseB = await world.publisher().publish({ sourceRevision: b });
      world.deploy();
      // Leave delivery incomplete by failing GRCInsight once, or complete B and clear dispatched.
      world.hooks.dispatch = (consumer) => {
        if (consumer.name === 'GRCInsight') throw new Error('temporary dispatch failure');
      };
      await world.publisher().resume();
      delete world.hooks.dispatch;
      world.dispatched.length = 0;

      // Alias regresses to failed-attested A; first rollback push crashes after recording alias-regressed.
      world.deploy(commitA);
      world.hooks.beforeArtifactPush = () => { throw new Error('simulated rollback push failure'); };
      await assert.rejects(world.publisher().resume(), /simulated rollback push failure/);
      delete world.hooks.beforeArtifactPush;

      const recordsAfterCrash = await world.records();
      assert.equal(
        recordsAfterCrash.filter((r) => r.release_key === releaseB.release_key && r.stage === 'alias-regressed').length,
        1,
      );
      assert.equal(world.remoteTip('vercel-production'), releaseB.release_ref);

      // On retry, origin probe fails (network error / HTTP 503). resume() must still repair via rollback,
      // never return outcome "serving", and never dispatch consumers for the regressed tip.
      const repaired = await world.publisher({ fetchUrl: failingFetch }).resume();
      assert.equal(repaired.tip.outcome, 'alias-regressed');
      assert.notEqual(world.remoteTip('vercel-production'), releaseB.release_ref);
      const descriptor = world.readDescriptor(world.remoteTip('vercel-production'));
      assert.equal(descriptor.kind, 'rollback');
      assert.equal(descriptor.rollback_of, releaseB.release_key);
      assert.deepEqual(world.dispatched, []);
      const finalRecords = await world.records();
      assert.equal(
        finalRecords.filter((r) => r.release_key === releaseB.release_key && r.stage === 'alias-regressed').length,
        1,
      );
    });
  }
});

test('only sources on remote main with current publication authority can advance', async t => {
  const world = createWorld(t);
  const enabled = world.commitSource(world.payload, OFF);
  world.commitSource(world.payload, DISABLED);
  git(world.source, 'commit', '--quiet', '--allow-empty', '-m', 'local change');
  const local = git(world.source, 'rev-parse', 'HEAD');
  const publisher = world.publisher({ buildPayload: async () => assert.fail('must not build') });
  await assert.rejects(publisher.publish({ sourceRevision: local }), /main history/);
  await assert.rejects(publisher.publish({ sourceRevision: enabled }), /current main/);
  assert.equal(world.remoteTip('vercel-production'), null);
  assert.equal(world.remoteTip('publication-state'), null);
});
