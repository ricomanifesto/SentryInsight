// Publication rules this repository checks beside the shared kit's own tests. The
// kit's files are pinned by digest, so these live outside it and use its fixtures.
const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const { createAdmission } = require('../../publication/kit/admission');
const { canonicalJson } = require('../../publication/kit/canonical');
const { loadSiteConfig } = require('../../publication/kit/config');
const { createGit } = require('../../publication/kit/git');
const { createStore } = require('../../publication/kit/store');
const { GIT_ENV, git, sha256, siteConfig, tempDir, writeFiles } = require('../../publication/test/helpers');
const { createWorld } = require('../../publication/test/world');

const RUNTIME = path.resolve(__dirname, '..', '..', 'publication', 'kit', '_runtime.js');
const OFF = { mode: 'prepare', proof: 'off' };
const ON = { mode: 'prepare', proof: 'on' };
const DISABLED = { mode: 'disabled', proof: 'off' };
const INSIGHT = { site: 'SentryInsight', repository: 'ricomanifesto/SentryInsight', consumers: [] };

function siteRepository(t, files) {
  const root = tempDir(t, 'publication-rules-');
  const remote = path.join(root, 'remote.git');
  const repo = path.join(root, 'site');
  git(root, 'init', '--quiet', '--bare', remote);
  writeFiles(repo, files);
  git(repo, 'init', '--quiet', '--initial-branch=main');
  git(repo, 'remote', 'add', 'origin', remote);
  git(repo, 'add', '--all');
  git(repo, 'commit', '--quiet', '-m', 'source');
  git(repo, 'push', '--quiet', 'origin', 'HEAD:refs/heads/main');
  return { root, remote, repo };
}

function admissionWorld(t) {
  const { remote, repo } = siteRepository(t, { 'README.md': 'consumer\n' });
  const admission = (overrides = {}) => createAdmission({
    repoRoot: repo,
    remote,
    config: loadSiteConfig(siteConfig(INSIGHT)),
    consumer: 'SentryInsight',
    fetchUrl: async (url) => assert.fail(`unexpected request for ${url}`),
    gitEnv: GIT_ENV,
    sleep: async () => {},
    ...overrides,
  });
  const store = createStore({
    git: createGit(repo, { env: GIT_ENV }), remote, branch: 'publication-admission', site: 'SentryInsight',
  });
  return { admission, store, records: async () => (await admission().readState()).records };
}

const scheduled = (run, extra = {}) => ({
  eventName: 'schedule', payload: null, runId: String(run), runAttempt: '1', readmit: false, ...extra,
});

test('a release is pushed only if its source is still authorized once it is built', async t => {
  const publishDuring = async (changeMain) => {
    const world = createWorld(t);
    const source = world.commitSource(world.payload, OFF);
    let ready = 0;
    world.hooks.beforeArtifactPush = () => {
      ready += 1;
      changeMain(world);
    };
    const publishing = world.publisher().publish({ sourceRevision: source });
    const result = await publishing.catch((error) => error);
    assert.equal(ready, 1, 'the release was ready to push');
    return { world, result };
  };

  const moved = await publishDuring((world) => world.commitSource({ 'index.html': 'Newer' }, OFF));
  assert.equal(moved.result.outcome, 'released');
  assert.equal(moved.world.remoteTip('vercel-production'), moved.result.release_ref);

  const disabled = await publishDuring((world) => world.commitSource(world.payload, DISABLED));
  assert.equal(disabled.world.remoteTip('vercel-production'), null, 'nothing was pushed');
  assert.match(disabled.result.message, /differs from current main/);

  const removed = await publishDuring((world) => {
    git(world.source, 'checkout', '--quiet', '--orphan', 'rewritten');
    git(world.source, 'commit', '--quiet', '-m', 'rewritten history');
    git(world.source, 'push', '--quiet', '--force', 'origin', 'HEAD:refs/heads/main');
  });
  assert.equal(removed.world.remoteTip('vercel-production'), null, 'nothing was pushed');
  assert.match(removed.result.message, /outside remote main history/);
});

test('recovery and readmission leave a generation that started after the inspection alone', async (t) => {
  for (const readmit of [false, true]) {
    for (const replaced of [false, true]) {
      const name = `${readmit ? 'readmission' : 'recovery'}, ${replaced ? 'replaced' : 'unchanged'}`;
      await t.test(name, async (sub) => {
        const world = admissionWorld(sub);
        const start = async (extra) => {
          const claim = await world.admission().admit(scheduled(1, extra));
          assert.equal(claim.decision, 'admitted');
          await world.admission().invoked({ admissionKey: claim.admission_key, runId: '1' });
          return claim.admission_key;
        };
        const key = await start();
        let inspections = 0;
        const result = await world.admission({
          findRecoveredReport: async () => {
            inspections += 1;
            // An operator readmits the first run, which starts again under its key.
            if (replaced) assert.equal(await start({ runAttempt: '2', readmit: true }), key);
            return !readmit;
          },
        }).admit(scheduled(2, { readmit }));
        assert.equal(inspections, 1);

        const latest = (await world.records()).filter((record) => record.admission_key === key).at(-1);
        if (replaced) {
          assert.equal(latest.stage, 'invoked', 'the new generation is still running');
          // An explicit readmission still claims its own key, but cannot start beside it.
          assert.equal(result.decision, readmit ? 'admitted' : 'uncertain');
          if (readmit) {
            await assert.rejects(world.admission().invoked({ admissionKey: 'run:2', runId: '2' }), /run:1/);
          }
          assert.equal(
            await world.admission().complete({ admissionKey: key, runId: '1', outcome: 'published' }),
            'completed',
          );
        } else {
          assert.equal(latest.stage, readmit ? 'readmitted' : 'completed');
          assert.equal(result.decision, 'admitted');
        }
      });
    }
  }
});

// Stands in for the static artifact builder: writes the smallest valid store and
// records the environment it was given.
const RECORDING_BUILDER = `
const fs = require('node:fs');
const path = require('node:path');
const output = process.argv[process.argv.indexOf('--output') + 1];
const artifact = path.join(output, 'build', 'artifact');
fs.mkdirSync(artifact, { recursive: true });
fs.writeFileSync(path.join(output, 'current.json'), JSON.stringify({ build: 'build' }));
fs.writeFileSync(path.join(artifact, 'index.html'), 'Preview');
fs.writeFileSync(path.join(artifact, 'current-findings.json'), '{}');
fs.writeFileSync('builder-environment.json', JSON.stringify(process.env));
`;

test('the publish command keeps publisher credentials out of the payload build', (t) => {
  const { root, repo } = siteRepository(t, {
    'builder.js': RECORDING_BUILDER,
    'publication/site.json': JSON.stringify(siteConfig({
      ...INSIGHT, publication: DISABLED, payload_builder: ['node', 'builder.js'],
    })),
  });
  const source = git(repo, 'rev-parse', 'HEAD');

  const credentials = {
    GH_TOKEN: 'fixture-publisher',
    REPO_ACCESS_TOKEN: 'fixture-dispatch',
    GIT_CONFIG_COUNT: '1',
    GIT_CONFIG_KEY_0: 'http.https://example.invalid/.extraheader',
    GIT_CONFIG_VALUE_0: 'AUTHORIZATION: fixture-git',
  };
  const outputs = path.join(root, 'outputs');
  const run = childProcess.spawnSync(process.execPath, [
    '-e',
    'const [runtime, repoRoot, ...argv] = process.argv.slice(1); require(runtime).cli.runCli({ argv, repoRoot });',
    RUNTIME, repo, 'publish', '--source', source,
  ], { cwd: root, encoding: 'utf8', env: { ...GIT_ENV, ...credentials, GITHUB_OUTPUT: outputs, GITHUB_STEP_SUMMARY: '' } });

  assert.equal(run.status, 0, run.stderr);
  assert.match(fs.readFileSync(outputs, 'utf8'), /^outcome=disabled$/m);
  const environment = JSON.parse(fs.readFileSync(path.join(repo, 'builder-environment.json'), 'utf8'));
  assert.equal(environment.PATH, process.env.PATH);
  assert.equal(environment.GIT_CONFIG_VALUE_0, repo);
  assert.doesNotMatch(JSON.stringify(environment), /fixture-(publisher|dispatch|git)/);
});

test('model requests are reserved only for the commit that is checked out', async (t) => {
  const { root, repo } = siteRepository(t, { 'publication/site.json': JSON.stringify(siteConfig(INSIGHT)) });
  const earlier = git(repo, 'rev-parse', 'HEAD');
  git(repo, 'commit', '--quiet', '--allow-empty', '-m', 'newer source');
  const current = git(repo, 'rev-parse', 'HEAD');
  const evidence = path.join(root, 'evidence.json');
  fs.writeFileSync(evidence, '{}');
  // Every method answers with its own name, so a result shows what was reached.
  const reached = async (command, ...revision) => {
    const admission = new Proxy({}, {
      get: (_, method) => async () => { throw new Error(`reached ${method}`); },
    });
    const argv = [
      command, ...revision, '--key', 'run:1', '--run-id', '1',
      '--billing-evidence', evidence, '--evidence-sha256', sha256(canonicalJson({})),
    ];
    const run = require(RUNTIME).cli.runCli({ argv, repoRoot: repo, makeAdmission: () => admission });
    return (await run.then(() => assert.fail(`${command} ended`), (error) => error)).message;
  };

  for (const [command, method] of [
    ['request-reserve', 'reserveRequest'],
    ['request-finish', 'finishRequest'],
    ['repair-reserve', 'reserveRepair'],
    ['repair-finish', 'finishRepair'],
    ['verification-reserve', 'reserveVerification'],
    ['verification-triage', 'claimVerificationTriage'],
    ['verification-report', 'assertVerificationReport'],
  ]) {
    assert.equal(await reached(command, '--revision', current), `reached ${method}`);
    assert.match(await reached(command, '--revision', earlier), /source revision mismatch/, command);
    assert.match(await reached(command), /source revision mismatch/, command);
  }
});

test('a rollback needs a reason', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, ON);
  const release = await world.publisher().publish({ sourceRevision: source });
  world.deploy();
  await world.publisher().resume();
  const rollback = (reason) => world.publisher().rollback({ targetReleaseKey: release.release_key, reason });

  for (const reason of ['', undefined]) await assert.rejects(rollback(reason), /needs a reason/);
  assert.equal(world.remoteTip('vercel-production'), release.release_ref, 'nothing was pushed');

  // The same request is accepted once it has a reason.
  await rollback('operator request');
  assert.equal(world.readDescriptor(world.remoteTip('vercel-production')).kind, 'rollback');
});

test('only a full commit id can be published or seed the delivery history', async (t) => {
  const world = createWorld(t);
  const source = world.commitSource(world.payload, OFF);
  const seed = (revision) => world.publisher().seed({
    consumers: { GRCInsight: revision }, attestation: 'fixture dispatch history',
  });

  // Git itself would take most of these for the commit that is accepted below.
  for (const name of ['main', 'HEAD', source.slice(0, 12), source.toUpperCase(), `${source}\n`, '']) {
    await assert.rejects(world.publisher().publish({ sourceRevision: name }), /must be a full commit id/, name);
    await assert.rejects(seed(name), /must be a full commit id or none/, name);
  }
  assert.equal(world.remoteTip('vercel-production'), null, 'nothing was pushed');
  assert.deepEqual(await world.records(), []);

  assert.equal((await seed(source)).outcome, 'seeded');
  assert.equal((await seed('none')).outcome, 'seeded');
  assert.equal((await world.publisher().publish({ sourceRevision: source })).outcome, 'released');
});

test('a paid verification needs the first manual attempt of a run that holds its own claim', async (t) => {
  const { admission, store } = admissionWorld(t);
  const now = () => new Date('2026-11-17T16:10:00.000Z');
  const period = { periodStart: '2026-11-01T00:00:00.000Z', periodEnd: '2026-12-01T00:00:00.000Z' };
  const claim = (key, run, attempt, event = 'workflow_dispatch') => ['admitted', 'invoked'].map((stage) => ({
    stage, admission_key: key, run_id: run, event, run_attempt: attempt,
  }));
  const digest = `digest:${'d'.repeat(40)}`;
  await store.append(() => [
    { stage: 'pilot_opening', ...period, amountMicrousd: 0 },
    { stage: 'spend_reserved', generationToken: 'held', amountMicrousd: 7251456 },
    ...claim('run:1', '1', '2'),
    ...claim(digest, '2', '1'),
    ...claim('run:4', '3', '1'),
    ...claim('run:6', '6', '1', 'schedule'),
    ...claim('run:5', '5', '1'),
  ]);
  const evidence = {
    ...period, billing: 'credits-no-applicable-byok', coverage: 'all-applicable-ci-keys',
    actualMicrousd: 100000, checkedAt: '2026-11-17T16:00:00.000Z', scopeSha256: 'b'.repeat(64),
  };
  const reserve = (admissionKey, runId) => admission({ now }).reserveVerification({
    admissionKey, runId, revision: 'a'.repeat(40), runAttempt: '1', evidence,
  });

  for (const [key, run, reason] of [
    ['run:1', '1', 'a second attempt'],
    [digest, '2', 'the claim of a release'],
    ['run:4', '3', 'the claim of another run'],
    ['run:6', '6', 'a scheduled run'],
  ]) {
    await assert.rejects(reserve(key, run), /owned first manual attempt/, reason);
  }
  assert.equal((await reserve('run:5', '5')).reservedMicrousd, 7956100);
});
