#!/usr/bin/env node
// Deterministic build and drift-check script for the Effect-TS publication
// engine. Compiles publication/src/*.ts into zero-dependency CommonJS bundles
// targeting Node 24 so CI workflows and the hosting adapter run without
// node_modules.
import childProcess from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PUB_DIR = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(import.meta.url);

const KIT_SHIMS = [
  ['admission.js', 'admission'],
  ['artifact.js', 'artifact'],
  ['canonical.js', 'canonical'],
  ['config.js', 'config'],
  ['content.js', 'content'],
  ['git.js', 'git'],
  ['proof.js', 'proof'],
  ['publisher.js', 'publisher'],
  ['release.js', 'release'],
  ['repair-budget.js', 'repairBudget'],
  ['request-budget.js', 'requestBudget'],
  ['store.js', 'store'],
  ['verification-budget.js', 'verificationBudget'],
];

const CLI_SHIM = `#!/usr/bin/env node
// Generated from publication/src/cli.ts via publication/build.mjs.
'use strict';

const path = require('node:path');
const { createAdmission } = require('./kit/admission');
const { runCli } = require('./kit/_runtime').cli;

runCli({
  argv: process.argv.slice(2),
  repoRoot: path.resolve(__dirname, '..'),
  makeAdmission(options) {
    const admission = createAdmission({
      ...options,
    });
    return admission;
  },
}).catch((error) => {
  process.stderr.write(\`publication failed: \${error.message}\\n\`);
  process.exitCode = 1;
});
`;

function shimContent(exportName) {
  return `// Generated from publication/src via publication/build.mjs.\n'use strict';\n\nmodule.exports = require('./_runtime').${exportName};\n`;
}

function configuredNodePaths() {
  return (process.env.NODE_PATH || '')
    .split(path.delimiter)
    .map((entry) => entry.trim())
    .filter(Boolean);
}

function loadEsbuild() {
  return require('esbuild');
}

async function bundleFile(esbuild, options) {
  const result = await esbuild.build({
    absWorkingDir: PUB_DIR,
    bundle: true,
    platform: 'node',
    target: 'node24',
    format: 'cjs',
    external: ['node:*'],
    minify: true,
    keepNames: true,
    legalComments: 'none',
    sourcemap: false,
    write: false,
    nodePaths: configuredNodePaths(),
    ...options,
  });
  if (result.outputFiles.length !== 1) {
    throw new Error(`expected 1 output file, got ${result.outputFiles.length}`);
  }
  return Buffer.from(result.outputFiles[0].contents);
}

async function buildArtifacts() {
  const esbuild = loadEsbuild();
  const runtimeBytes = await bundleFile(esbuild, {
    entryPoints: [path.join(PUB_DIR, 'src', 'index.ts')],
    outfile: path.join(PUB_DIR, 'kit', '_runtime.js'),
  });
  const adapterBytes = await bundleFile(esbuild, {
    entryPoints: [path.join(PUB_DIR, 'src', 'adapter.ts')],
    outfile: path.join(PUB_DIR, 'adapter', 'build.js'),
    banner: { js: '#!/usr/bin/env node' },
  });

  const outputs = new Map([
    ['kit/_runtime.js', { bytes: runtimeBytes, executable: false }],
    ['adapter/build.js', { bytes: adapterBytes, executable: true }],
    ['cli.js', { bytes: Buffer.from(CLI_SHIM, 'utf8'), executable: true }],
  ]);

  for (const [filename, exportName] of KIT_SHIMS) {
    outputs.set(`kit/${filename}`, {
      bytes: Buffer.from(shimContent(exportName), 'utf8'),
      executable: false,
    });
  }

  return outputs;
}

function runTypecheck() {
  const tsPkgPath = require.resolve('typescript/package.json');
  const tsDir = path.dirname(tsPkgPath);
  const tscBin = path.join(tsDir, 'bin', 'tsc');
  const effectPkgDir = path.dirname(require.resolve('effect/package.json'));
  const nodeTypesDir = path.dirname(require.resolve('@types/node/package.json'));
  const typesRoot = path.dirname(nodeTypesDir);

  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), 'publication-tsc-'));
  try {
    const tempConfig = path.join(scratch, 'tsconfig.json');
    fs.writeFileSync(
      tempConfig,
      `${JSON.stringify(
        {
          extends: path.join(PUB_DIR, 'tsconfig.json'),
          compilerOptions: {
            typeRoots: [typesRoot],
            paths: {
              effect: [path.join(effectPkgDir, 'dist', 'index.d.ts')],
              'effect/*': [path.join(effectPkgDir, 'dist', '*')],
            },
          },
          include: [path.join(PUB_DIR, 'src', '**', '*.ts')],
        },
        null,
        2,
      )}\n`,
    );
    const run = childProcess.spawnSync(process.execPath, [tscBin, '--noEmit', '-p', tempConfig], {
      cwd: PUB_DIR,
      stdio: 'inherit',
    });
    if (run.status !== 0) {
      process.exitCode = run.status ?? 1;
    }
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
}

async function main() {
  const args = new Set(process.argv.slice(2));
  if (args.has('--typecheck')) {
    runTypecheck();
    return;
  }

  const checkOnly = args.has('--check');
  const outputs = await buildArtifacts();

  if (checkOnly) {
    const drifted = [];
    for (const [relativePath, { bytes }] of outputs) {
      const target = path.join(PUB_DIR, ...relativePath.split('/'));
      if (!fs.existsSync(target) || !fs.readFileSync(target).equals(bytes)) {
        drifted.push(relativePath);
      }
    }
    if (drifted.length > 0) {
      process.stderr.write(
        `publication build is out of date:\n${drifted.map((item) => `  - publication/${item}`).join('\n')}\n`,
      );
      process.exitCode = 1;
    }
    return;
  }

  for (const [relativePath, { bytes, executable }] of outputs) {
    const target = path.join(PUB_DIR, ...relativePath.split('/'));
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, bytes);
    if (executable) fs.chmodSync(target, 0o755);
  }
}

main().catch((error) => {
  process.stderr.write(`publication build failed: ${error.message}\n`);
  process.exitCode = 1;
});
