// Time limits for the commands the publisher starts. Real Git talks to a local
// server that accepts connections and never answers, or to a local repository.
const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');
const test = require('node:test');

const { cli } = require('../kit/_runtime');
const { CompareAndSetLost, createGit } = require('../kit/git');
const { createStore } = require('../kit/store');
const { GIT_ENV, git, tempDir } = require('./helpers');
const { createWorld } = require('./world');

const ACTIVE = { mode: 'active', proof: 'on' };

function repository(t) {
  const root = tempDir(t, 'publication-git-limit-');
  const source = path.join(root, 'source');
  const remote = path.join(root, 'remote.git');
  git(root, 'init', '--quiet', '--bare', remote);
  git(root, 'init', '--quiet', '--initial-branch=main', source);
  git(source, 'commit', '--quiet', '--allow-empty', '-m', 'first');
  git(source, 'commit', '--quiet', '--allow-empty', '-m', 'second');
  git(source, 'push', '--quiet', remote, 'HEAD~1:refs/heads/state');
  return {
    source,
    remote,
    first: git(source, 'rev-parse', 'HEAD~1'),
    second: git(source, 'rev-parse', 'HEAD'),
    tip: () => git(remote, 'rev-parse', 'refs/heads/state'),
  };
}

// A killed process can stay listed for a moment.
async function eventually(check, attempts = 200) {
  for (let tries = 0; tries < attempts && !check(); tries += 1) await new Promise((resolve) => setTimeout(resolve, 50));
  return check();
}

const running = (text) => childProcess.execFileSync('ps', ['-axww', '-o', 'pid,command'], { encoding: 'utf8' })
  .split('\n').filter((line) => line.includes(text));

// A container without an init process keeps an ended process listed as a zombie.
const hasEnded = (pid) => /^(Z.*)?$/.test(
  childProcess.spawnSync('ps', ['-o', 'stat=', '-p', String(pid)], { encoding: 'utf8' }).stdout.trim(),
);

const failure = (run) => {
  try {
    run();
  } catch (error) {
    return error;
  }
  return assert.fail('expected an error');
};

// Runs real Git, except that the chosen commands look cut off to the publisher.
function cutOff(t, when) {
  const { spawnSync } = childProcess;
  return t.mock.method(childProcess, 'spawnSync', (program, args, options) => {
    const action = when(program, args);
    if (!action) return spawnSync(program, args, options);
    const { pid } = action === 'before' ? spawnSync('git', ['--version']) : spawnSync(program, args, options);
    if (typeof action === 'function') action();
    return { pid, status: null, signal: 'SIGKILL', error: Object.assign(new Error('cut off'), { code: 'ETIMEDOUT' }) };
  });
}

test('a remote that never answers stops every network command, its helpers and leaks no credential', async (t) => {
  const { source, second } = repository(t);
  let received = '';
  const sockets = [];
  const server = net.createServer((socket) => {
    sockets.push(socket);
    socket.on('error', () => {});
    socket.on('data', (bytes) => { received += bytes; });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {
    server.close();
    for (const socket of sockets) socket.destroy();
  });
  const remote = `http://127.0.0.1:${server.address().port}/silent.git`;
  // The workflows pass credentials to Git this way.
  const env = {
    ...GIT_ENV,
    GIT_CONFIG_COUNT: '1',
    GIT_CONFIG_KEY_0: `http.${remote}.extraheader`,
    GIT_CONFIG_VALUE_0: 'AUTHORIZATION: basic Zml4dHVyZQ==',
  };
  // On a busy machine Git may need more time to reach the server.
  for (let seconds = 1; !received.includes('Zml4dHVyZQ=='); seconds *= 2) {
    assert.ok(seconds <= 16, 'Git never sent its credential to the server');
    const client = createGit(source, { commandLimitMs: seconds * 1_000, totalLimitMs: Infinity, env });
    const listed = failure(() => client.fetchBranch(remote, 'state'));
    const fetched = failure(() => client.run(['fetch', '--quiet', remote, 'state']));
    const pushed = failure(() => client.pushBranch(remote, second, 'state', null));
    assert.equal(listed.message, `git ls-remote did not finish within ${seconds} seconds`);
    assert.equal(fetched.message, `git fetch did not finish within ${seconds} seconds`);
    assert.equal(
      pushed.message,
      `push of state to ${remote} failed and its outcome is unknown: git ls-remote did not finish within ${seconds} seconds`,
    );
    for (const error of [listed, fetched, pushed]) assert.doesNotMatch(`${error.stack}${error.stderr}`, /Zml4dHVyZQ/);
    await eventually(() => received.includes('Zml4dHVyZQ=='), 10);
  }
  const helpers = () => running(remote);
  assert.ok(await eventually(() => helpers().length === 0), `still running: ${helpers().join('\n')}`);
});

test('a helper that holds the output open is ended, and the exit status is no answer', async (t) => {
  const { source, second } = repository(t);
  const bin = path.join(source, 'bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'git'), `#!/bin/sh\n(sleep 60; :) &\n`, { mode: 0o755 });
  const { spawnSync } = childProcess;
  let ended;
  t.mock.method(childProcess, 'spawnSync', (...args) => (ended = spawnSync(...args)));
  // The program itself has to end first, however slowly it starts.
  for (let limit = 500; ended?.status !== 0; limit *= 2) {
    assert.ok(limit <= 8_000, 'the program never ended before its helper');
    const client = createGit(source, { env: { ...GIT_ENV, PATH: `${bin}:${process.env.PATH}` }, commandLimitMs: limit });
    assert.throws(() => client.showFile(second, 'missing.json'), /^CommandStopped: git show did not finish within/);
  }
  assert.ok(await eventually(() => running(path.join(bin, 'git')).length === 0), 'the helper is still running');
});

test('a read that was cut off or never started is an error, not "absent" or "no"', (t) => {
  const { source, first, second } = repository(t);
  const working = createGit(source, { env: GIT_ENV });
  assert.equal(working.showFile(second, 'missing.json'), null);
  assert.equal(working.isAncestor(first, second), true);
  assert.equal(working.isAncestor(second, first), false);

  // A program that stops reading its input has still answered.
  assert.throws(
    () => working.run(['cat-file', '--no-such-option'], { input: Buffer.alloc(1 << 20) }),
    /^Error: git cat-file --no-such-option failed: error: unknown option/,
  );

  // Git waits for a writer that never comes while it reads its configuration.
  const pipe = path.join(source, 'config.pipe');
  childProcess.execFileSync('mkfifo', [pipe]);
  const hung = createGit(source, { env: { ...GIT_ENV, GIT_CONFIG_GLOBAL: pipe }, commandLimitMs: 300 });
  assert.throws(() => hung.showFile(second, 'missing.json'), /^CommandStopped: git show did not finish within 0\.3 seconds$/);
  assert.throws(() => hung.isAncestor(second, first), /^CommandStopped: git merge-base did not finish/);

  const missing = createGit(source, { env: { PATH: source } });
  assert.throws(() => missing.showFile(second, 'missing.json'), /^CommandStopped: git show could not start: ENOENT$/);
  assert.throws(() => missing.pushBranch('origin', second, 'state', first), /^CommandStopped: git push could not start: ENOENT$/);
});

test('a push that lands although the client was cut off counts as pushed, and its helpers end', async (t) => {
  const { spawnSync } = childProcess;
  let pushLimitMs = 1_000;
  t.mock.method(childProcess, 'spawnSync', (program, args, options) => spawnSync(
    program, args, args[0] === 'push' ? { ...options, timeout: pushLimitMs } : options,
  ));
  // The hook runs once the branch has moved. A push that was cut off before
  // that shows nothing, so it is tried again with more time.
  for (let hookPid = 0; !hookPid; pushLimitMs *= 2) {
    assert.ok(pushLimitMs <= 16_000, 'the push never reached the remote branch');
    const { source, remote, first, second, tip } = repository(t);
    const pidFile = path.join(remote, 'hook.pid');
    fs.writeFileSync(
      path.join(remote, 'hooks', 'post-receive'),
      `#!/bin/sh\necho $$ > "${pidFile}.new" && mv "${pidFile}.new" "${pidFile}"\nexec sleep 60\n`,
      { mode: 0o755 },
    );
    let error = null;
    try {
      createGit(source, { env: GIT_ENV }).pushBranch(remote, second, 'state', first);
    } catch (caught) {
      error = caught;
    }
    if (!fs.existsSync(pidFile)) continue;
    hookPid = Number(fs.readFileSync(pidFile, 'utf8'));
    assert.equal(error, null);
    assert.equal(tip(), second);
    assert.ok(await eventually(() => hasEnded(hookPid)), 'the remote side of the push is still running');
  }
});

test('after a push was cut off the remote decides between unchanged and moved', (t) => {
  const { source, remote, first, second, tip } = repository(t);
  const client = createGit(source, { env: GIT_ENV });
  const unchanged = cutOff(t, (_program, [command]) => command === 'push' && 'before');
  const error = failure(() => client.pushBranch(remote, second, 'state', first));
  assert.equal(error.message, `push of state to ${remote} failed: git push did not finish within 45 seconds, and it had not landed`);
  assert.equal(tip(), first);
  unchanged.mock.restore();

  const other = client.commitFiles(new Map([['other.txt', 'other']]), { parent: first, message: 'other writer' });
  git(source, 'push', '--quiet', remote, `${other}:refs/heads/state`);
  cutOff(t, (_program, [command]) => command === 'push' && 'before');
  assert.ok(failure(() => client.pushBranch(remote, second, 'state', first)) instanceof CompareAndSetLost);
});

test('a record is written once when its push is cut off and another writer builds on it', async (t) => {
  const { source, remote } = repository(t);
  const store = () => createStore({
    git: createGit(source, { env: GIT_ENV }), remote, branch: 'records', site: 'SentryDigest',
  });
  await store().append(() => [{ stage: 'first' }]);
  let pushes = 0;
  const next = () => {
    const clone = path.join(path.dirname(source), 'clone');
    git(source, 'clone', '--quiet', '--branch=records', remote, clone);
    const state = JSON.parse(fs.readFileSync(path.join(clone, 'state.json'), 'utf8'));
    state.records.push({ stage: 'other-writer' });
    fs.writeFileSync(path.join(clone, 'state.json'), JSON.stringify(state));
    git(clone, 'commit', '--quiet', '--all', '-m', 'other writer');
    git(clone, 'push', '--quiet', 'origin', 'records');
  };
  const cut = cutOff(t, (_program, [command]) => {
    if (command !== 'push') return false;
    pushes += 1;
    return pushes === 1 && next;
  });
  await store().append(() => [{ stage: 'sent' }]);
  cut.mock.restore();
  assert.deepEqual((await store().read()).records.map(({ stage }) => stage), ['first', 'sent', 'other-writer']);
});

test('a release whose push had an unknown outcome is adopted once by the next run', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  const sourceRevision = world.commitSource(world.payload, ACTIVE);
  let silent = false;
  const cut = cutOff(t, (_program, args) => {
    if (args[0] === 'push' && args.at(-1).endsWith('vercel-production')) silent = true;
    return silent && ['push', 'ls-remote'].includes(args[0]) && 'after';
  });
  await assert.rejects(world.publisher().publish({ sourceRevision }), /push of vercel-production .* its outcome is unknown/);
  cut.mock.restore();
  assert.deepEqual(await world.records(), []);

  world.deploy();
  assert.equal((await world.publisher().publish({ sourceRevision })).outcome, 'no-op');
  assert.equal(world.branchCommits('vercel-production').length, 1);
  assert.deepEqual((await world.records()).filter(({ stage }) => stage === 'released').map(({ recovered }) => recovered), [true]);
  assert.deepEqual(world.dispatched.map(({ consumer }) => consumer), ['SentryInsight', 'GRCInsight']);
});

test('a release that landed below a later one leaves the proof to the later one', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  const sourceRevision = world.commitSource(world.payload, ACTIVE);
  const later = world.commitSource({ 'news-data.json': '[{"id":2}]\n' }, ACTIVE, 'later');
  await world.publisher().publish({ sourceRevision: later });
  const laterRelease = world.remoteTip('vercel-production');
  for (const branch of ['vercel-production', 'publication-state']) git(world.remote, 'update-ref', '-d', `refs/heads/${branch}`);

  let landed;
  const buildOnTop = () => {
    landed = world.remoteTip('vercel-production');
    const message = git(world.remote, 'log', '-1', '--format=%B', laterRelease);
    const top = git(world.remote, 'commit-tree', `${laterRelease}^{tree}`, '-p', landed, '-m', message);
    git(world.remote, 'update-ref', 'refs/heads/vercel-production', top);
    world.deploy(top);
  };
  const cut = cutOff(t, (_program, args) => !landed && args[0] === 'push' && args.at(-1).endsWith('vercel-production') && buildOnTop);
  const result = await world.publisher().publish({ sourceRevision });
  cut.mock.restore();
  assert.equal(result.outcome, 'superseded');
  assert.equal(result.tip.outcome, 'serving');
  assert.deepEqual((await world.records()).filter((record) => record.release_ref === landed), []);
  assert.equal(world.branchCommits('vercel-production').length, 2);
});

test('a release is not sent when too little Git time is left to record it', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  await world.publisher().publish({ sourceRevision: world.commitSource(world.payload, ACTIVE) });
  world.deploy();
  const { spawnSync } = childProcess;
  let ms = 0;
  let nextCostMs = 0;
  const clock = t.mock.method(performance, 'now', () => ms);
  const spawn = t.mock.method(childProcess, 'spawnSync', (...args) => {
    ms += nextCostMs;
    nextCostMs = 0;
    return spawnSync(...args);
  });
  // The record before the send leaves 59 seconds, and the one after it needs more.
  world.hooks.dispatch = () => { nextCostMs = 60_000; };
  const publisher = world.publisher({
    fetchUrl: async (url) => {
      nextCostMs = ms === 0 ? 91_000 : 0;
      return world.served.fetchUrl(url);
    },
  });
  await publisher.resume().catch((error) => assert.match(error.message, /used its 150 seconds for Git/));
  spawn.mock.restore();
  clock.mock.restore();
  delete world.hooks.dispatch;
  await world.publisher().resume();
  assert.deepEqual(world.dispatched.map(({ consumer }) => consumer), ['SentryInsight', 'GRCInsight']);
  const refused = (await world.records()).filter(({ status }) => status === 'failed');
  assert.deepEqual(refused.map(({ consumer, reason }) => [consumer, reason]), [
    ['SentryInsight', 'not sent: too little Git time is left to record it'],
    ['GRCInsight', 'not sent: too little Git time is left to record it'],
  ]);
});

function useFixtureEnvironment(t) {
  for (const [name, value] of Object.entries({ ...GIT_ENV, GITHUB_OUTPUT: '', GITHUB_STEP_SUMMARY: '', REPO_ACCESS_TOKEN: 'fixture' })) {
    const before = process.env[name];
    process.env[name] = value;
    t.after(() => {
      if (before === undefined) delete process.env[name];
      else process.env[name] = before;
    });
  }
}

// Every command costs the same on the test clock, so each limit is predictable.
function watchCommands(t, costMs) {
  const { spawnSync } = childProcess;
  const commands = [];
  let ms = 0;
  t.mock.method(performance, 'now', () => ms);
  t.mock.method(childProcess, 'spawnSync', (program, args, options) => {
    if (options?.timeout === undefined) return spawnSync(program, args, options);
    commands.push({ line: [program, ...args].join(' '), timeout: options.timeout });
    ms += costMs;
    return spawnSync(program, args, options);
  });
  return commands;
}

test('one publisher run gives each Git command 45 seconds and all of them 150', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  await world.publisher().publish({ sourceRevision: world.commitSource(world.payload, ACTIVE) });
  world.deploy();
  useFixtureEnvironment(t);
  t.mock.method(globalThis, 'fetch', async (url) => {
    const { status, headers, body } = await world.served.fetchUrl(url);
    return new Response(body, { status, headers });
  });
  const commands = watchCommands(t, 4_000);
  await assert.rejects(cli.runCli({ argv: ['resume'], repoRoot: world.source }), /was not started: this run has used its 150 seconds for Git/);
  // The publisher and the check of the main branch use the same limit.
  assert.ok(commands.some(({ line }) => line.includes('fetch --quiet --no-tags origin +refs/heads/main')));
  assert.deepEqual(commands.map(({ timeout }) => timeout), commands.map((_, index) => Math.min(45_000, 150_000 - index * 4_000)));
  assert.equal(commands.length, 38);
});

test('an admission command shares one Git limit too', async (t) => {
  const world = createWorld(t, {
    publication: ACTIVE,
    configOverrides: { site: 'SentryInsight', repository: 'ricomanifesto/SentryInsight', consumers: [] },
  });
  const revision = world.commitSource(world.payload, ACTIVE);
  await createStore({ git: createGit(world.source, { env: GIT_ENV }), remote: world.remote, branch: 'publication-admission', site: 'SentryInsight' })
    .append(() => [{ stage: 'fixture' }]);
  useFixtureEnvironment(t);
  const commands = watchCommands(t, 50_000);
  const argv = ['request-reserve', '--key', 'run:1', '--run_id', '1', '--revision', revision, '--request_sha256', 'a'.repeat(64), '--limit', '1'];
  await assert.rejects(cli.runCli({ argv, repoRoot: world.source }), /was not started/);
  assert.deepEqual(commands.map(({ timeout }) => timeout), [45_000, 45_000, 45_000]);
});

test('a payload build that is cut off after two minutes rejects no source', async (t) => {
  const world = createWorld(t, { publication: ACTIVE });
  const sourceRevision = world.commitSource(world.payload, ACTIVE);
  useFixtureEnvironment(t);
  const cut = cutOff(t, (program) => program !== 'git' && 'before');
  await assert.rejects(
    cli.runCli({ argv: ['publish', '--source', sourceRevision], repoRoot: world.source }),
    /^CommandStopped: payload build did not finish within 120 seconds$/,
  );
  cut.mock.restore();
  assert.deepEqual(await world.records(), []);
});
