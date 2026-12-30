#!/usr/bin/env node
/**
 * Fails a run that admission held because an earlier generation was never
 * resolved, and says which run that was and what an operator can do.
 *
 * It only reads the admission log. The hold stays in place. The exit code is 1
 * even when the log cannot be read, because the run was held either way.
 */

import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { createAdmission } = require("../publication/kit/admission");
const { readSiteConfig } = require("../publication/kit/config");

const RUN_ID = /^[0-9]{1,20}$/;

async function readHoldingRun(key) {
  try {
    const repoRoot = path.resolve(".");
    const config = readSiteConfig(repoRoot);
    const { records } = await createAdmission({
      repoRoot,
      remote: "origin",
      config,
      consumer: config.site,
    }).readState();
    const invoked = records.findLast(
      (record) => record.admission_key === key && record.stage === "invoked",
    );
    if (RUN_ID.test(invoked?.run_id)) {
      return { id: invoked.run_id, startedAt: invoked.at };
    }
  } catch {
    // The key still identifies the hold.
  }
  const [kind, id] = key.split(":");
  return kind === "run" && RUN_ID.test(id) ? { id } : null;
}

const key = process.env.UNCERTAIN_KEY || "unknown";
const repository = `${process.env.GITHUB_SERVER_URL || "https://github.com"}/${process.env.GITHUB_REPOSITORY}`;
const run = await readHoldingRun(key);
const runUrl = run && `${repository}/actions/runs/${run.id}`;
const name = run ? `Run ${run.id}` : `An earlier run (admission key ${key})`;
const started = run?.startedAt ? `, started ${run.startedAt},` : "";

process.stdout.write(
  `::error title=Report generation is on hold::${name}${started} began a report and its result was never confirmed, so its model request may already have been charged. This run sent no model request and generated no report. Later runs are held too until an operator resolves it.${runUrl ? ` ${runUrl}` : ""}\n`,
);

if (process.env.GITHUB_STEP_SUMMARY) {
  const link = run ? `[Run ${run.id}](${runUrl})` : name;
  fs.appendFileSync(
    process.env.GITHUB_STEP_SUMMARY,
    [
      "## Report generation is on hold",
      "",
      `${link}${started} began a report and its result was never confirmed. Its model request may already have been charged, so this run sent no model request and generated no report.`,
      "",
      "What to do:",
      "",
      `1. Check the result of ${run ? "that run" : "the earlier run"} and the model provider's billing for its request.`,
      `2. If a second charge is acceptable, start [Generate Exploitation Report](${repository}/actions/workflows/generate-report.yml) by hand on \`main\` with \`readmit\` set to \`true\`. Do not re-run this run, because a re-run cannot send a model request.`,
      "",
      `Later runs are held too until then. See [failure recovery](${repository}/blob/main/FAILURE_RECOVERY.md).`,
      "",
    ].join("\n"),
  );
}

process.exitCode = 1;
