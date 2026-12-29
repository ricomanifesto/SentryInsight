// Publication rules this repository checks beside the shared kit's own tests. The
// kit's files are pinned by digest, so these live outside it and use its fixtures.
const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const { createAdmission } = require('../../publication/kit/admission');
const { loadSiteConfig } = require('../../publication/kit/config');
const { GIT_ENV, git, siteConfig, tempDir, writeFiles } = require('../../publication/test/helpers');
const { createWorld } = require('../../publication/test/world');

const RUNTIME = path.resolve(__dirname, '..', '..', 'publication', 'kit', '_runtime.js');
const OFF = { mode: 'prepare', proof: 'off' };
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
  return { admission, records: async () => (await admission().readState()).records };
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
