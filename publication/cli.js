#!/usr/bin/env node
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
  process.stderr.write(`publication failed: ${error.message}\n`);
  process.exitCode = 1;
});
