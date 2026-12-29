#!/usr/bin/env node
/**
 * Zero-token preflight check for scheduled backup report-generation runs.
 *
 * For non-schedule events (repository_dispatch, workflow_dispatch), generation
 * proceeds immediately without Git admission reads or network requests.
 *
 * For schedule events, reads the canonical publication-admission log via
 * publication/kit/admission and compares the live SentryDigest release
 * descriptor's digest_content_digest against the latest admission record that
 * names a digest. Generation is skipped only when that record completed with a
 * skippable outcome and SentryInsight's own live release was built from the
 * checked-out commit. The ledger records an outcome when the report is pushed,
 * before validation and publication, so it does not show that a report is live.
 * Any other outcome, read error or unresolved invocation lets generation run.
 */

import dns from "node:dns/promises";
import fs from "node:fs";
import https from "node:https";
import net from "node:net";
import path from "node:path";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);
const { createAdmission } = require("../publication/kit/admission");
const { readSiteConfig } = require("../publication/kit/config");
const { createGit } = require("../publication/kit/git");
const { urlFor } = require("../publication/kit/proof");
const { LAYOUT, SHA1, SHA256 } = require("../publication/kit/release");

export const DEFAULT_TIMEOUT_MS = 10_000;
export const MAX_DESCRIPTOR_BYTES = 256 * 1024;

// Narrower than the kit's conclusive outcomes: a rejected ("not-published") or
// "retained" generation settles its admission but still needs the backup run.
const SKIPPABLE_OUTCOMES = new Set(["published", "unchanged", "recovered"]);

export const KEY_STAGES = new Set([
  "admitted",
  "invoked",
  "completed",
  "readmitted",
  "abandoned",
]);

function parseIpv4(address) {
  const parts = address.split(".");
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d+$/.test(part)) return null;
    const octet = Number(part);
    if (octet < 0 || octet > 255) return null;
    value = ((value << 8) | octet) >>> 0;
  }
  return value;
}

function inIpv4Cidr(value, base, prefixLen) {
  const mask = prefixLen === 0 ? 0 : (~0 << (32 - prefixLen)) >>> 0;
  return (value & mask) === (base & mask);
}

const IPV4_NON_GLOBAL_CIDRS = [
  [0x00000000, 8], // 0.0.0.0/8
  [0x0a000000, 8], // 10.0.0.0/8
  [0x64400000, 10], // 100.64.0.0/10
  [0x7f000000, 8], // 127.0.0.0/8
  [0xa9fe0000, 16], // 169.254.0.0/16
  [0xac100000, 12], // 172.16.0.0/12
  [0xc0000000, 24], // 192.0.0.0/24
  [0xc0000200, 24], // 192.0.2.0/24
  [0xc0586300, 24], // 192.88.99.0/24
  [0xc0a80000, 16], // 192.168.0.0/16
  [0xc6120000, 15], // 198.18.0.0/15
  [0xc6336400, 24], // 198.51.100.0/24
  [0xcb007100, 24], // 203.0.113.0/24
  [0xe0000000, 4], // 224.0.0.0/4
  [0xf0000000, 4], // 240.0.0.0/4
];

function parseIpv6Groups(address) {
  if (address.includes("%")) return null;
  let normalized = address.toLowerCase();
  // Convert trailing embedded IPv4 (e.g., ::ffff:127.0.0.1) to two 16-bit groups.
  const lastColon = normalized.lastIndexOf(":");
  if (lastColon !== -1 && normalized.slice(lastColon + 1).includes(".")) {
    const ipv4 = parseIpv4(normalized.slice(lastColon + 1));
    if (ipv4 === null) return null;
    const high = ((ipv4 >>> 16) & 0xffff).toString(16);
    const low = (ipv4 & 0xffff).toString(16);
    normalized = `${normalized.slice(0, lastColon + 1)}${high}:${low}`;
  }
  const halves = normalized.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  const missing = 8 - (left.length + right.length);
  if (halves.length === 1 && missing !== 0) return null;
  if (halves.length === 2 && missing < 1) return null;
  const groups = [...left, ...Array(Math.max(0, missing)).fill("0"), ...right];
  if (groups.length !== 8) return null;
  const values = [];
  for (const group of groups) {
    if (!/^[0-9a-f]{1,4}$/.test(group)) return null;
    values.push(parseInt(group, 16));
  }
  return values;
}

export function isPublicUnicastIp(address) {
  if (typeof address !== "string" || !address || address.includes("%")) {
    return false;
  }
  const family = net.isIP(address);
  if (family === 4) {
    const value = parseIpv4(address);
    if (value === null) return false;
    return !IPV4_NON_GLOBAL_CIDRS.some(([base, prefix]) =>
      inIpv4Cidr(value, base, prefix),
    );
  }
  if (family === 6) {
    const g = parseIpv6Groups(address);
    if (!g) return false;
    // Must be inside 2000::/3 (global unicast).
    if ((g[0] & 0xe000) !== 0x2000) return false;
    // Exclude Teredo (2001::/32), benchmarking (2001:2::/48), ORCHID (2001:10::/28, 2001:20::/28),
    // documentation (2001:db8::/32), 6to4 (2002::/16), and 3fff::/20 documentation.
    if (g[0] === 0x2001 && g[1] === 0x0000) return false;
    if (g[0] === 0x2001 && g[1] === 0x0002 && g[2] === 0x0000) return false;
    if (g[0] === 0x2001 && (g[1] & 0xfff0) === 0x0010) return false;
    if (g[0] === 0x2001 && (g[1] & 0xfff0) === 0x0020) return false;
    if (g[0] === 0x2001 && g[1] === 0x0db8) return false;
    if (g[0] === 0x2002) return false;
    if (g[0] === 0x3fff && (g[1] & 0xf000) === 0x0000) return false;
    return true;
  }
  return false;
}

export function validatePublicHttpsUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl || /[\u0000-\u001f\u007f]/.test(rawUrl)) {
    throw new Error("descriptor URL is malformed");
  }
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error("descriptor URL is malformed");
  }
  if (parsed.protocol !== "https:") {
    throw new Error("descriptor URL must use https");
  }
  if (parsed.username || parsed.password) {
    throw new Error("descriptor URL must not contain credentials");
  }
  if (parsed.port) {
    throw new Error("descriptor URL must use default https port");
  }
  const host = parsed.hostname.toLowerCase();
  if (
    !host ||
    host === "localhost" ||
    host.endsWith(".localhost") ||
    net.isIP(host.replace(/^\[|\]$/g, "")) !== 0 ||
    !host.includes(".")
  ) {
    throw new Error("descriptor URL host must be a public domain name");
  }
  return parsed;
}

export async function defaultFetchUrl(
  rawUrl,
  {
    timeoutMs = DEFAULT_TIMEOUT_MS,
    maxBytes = MAX_DESCRIPTOR_BYTES,
    lookupAll = (host) => dns.lookup(host, { all: true, verbatim: true }),
    requestImpl = https.request,
  } = {},
) {
  const parsed = validatePublicHttpsUrl(rawUrl);
  const resolved = await lookupAll(parsed.hostname);
  if (!Array.isArray(resolved) || resolved.length === 0) {
    throw new Error("descriptor host resolution returned no addresses");
  }
  for (const entry of resolved) {
    if (!entry || !isPublicUnicastIp(entry.address)) {
      throw new Error("descriptor host resolved to a non-public address");
    }
  }
  const pinned = resolved[0];
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (err, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (err) reject(err);
      else resolve(value);
    };

    const req = requestImpl(
      {
        protocol: "https:",
        hostname: parsed.hostname,
        port: 443,
        path: `${parsed.pathname}${parsed.search}`,
        method: "GET",
        servername: parsed.hostname,
        headers: {
          Host: parsed.hostname,
          Accept: "application/json",
          "User-Agent": "SentryInsight-Schedule-Preflight/1",
        },
        // Answer only from the addresses vetted above. Node asks for the whole
        // list (`all`) when it may try more than one address family.
        lookup: (_host, opts, cb) => {
          if (opts.all) cb(null, resolved);
          else cb(null, pinned.address, pinned.family);
        },
      },
      (res) => {
        const chunks = [];
        let total = 0;
        res.on("data", (chunk) => {
          const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
          total += buf.length;
          if (total > maxBytes) {
            req.destroy();
            finish(new Error("descriptor response exceeded size limit"));
            return;
          }
          chunks.push(buf);
        });
        res.on("end", () => {
          finish(null, {
            status: res.statusCode ?? 0,
            headers: res.headers ?? {},
            body: Buffer.concat(chunks),
          });
        });
        res.on("error", (err) => finish(err));
      },
    );

    const timer = setTimeout(() => {
      req.destroy();
      finish(new Error("descriptor fetch timed out"));
    }, timeoutMs);

    req.on("error", (err) => finish(err));
    req.end();
  });
}

export function latestByKey(records) {
  const latest = new Map();
  for (const record of records) {
    if (
      record &&
      typeof record === "object" &&
      typeof record.admission_key === "string" &&
      typeof record.stage === "string" &&
      KEY_STAGES.has(record.stage)
    ) {
      latest.set(record.admission_key, record);
    }
  }
  return latest;
}

function parseDescriptorObject(response) {
  if (!response || response.status !== 200) {
    return null;
  }
  const text = Buffer.isBuffer(response.body)
    ? response.body.toString("utf8")
    : typeof response.body === "string"
      ? response.body
      : response.body instanceof Uint8Array
        ? Buffer.from(response.body).toString("utf8")
        : "";
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return null;
  }
  return parsed;
}

export function parseLiveDigestDescriptor(response) {
  const parsed = parseDescriptorObject(response);
  if (!parsed) {
    return null;
  }
  if (parsed.site !== "SentryDigest" || parsed.kind !== "release") {
    return null;
  }
  if (typeof parsed.release_key !== "string" || !SHA256.test(parsed.release_key)) {
    return null;
  }
  const identity = parsed.content_identity;
  if (!identity || typeof identity !== "object" || Array.isArray(identity)) {
    return null;
  }
  if (
    typeof identity.digest_content_digest !== "string" ||
    !SHA256.test(identity.digest_content_digest)
  ) {
    return null;
  }
  return {
    release_key: parsed.release_key,
    digest_content_digest: identity.digest_content_digest,
  };
}

function findSkippableRelease(records, digest) {
  const lastRelease = records.findLast(
    (record) =>
      record &&
      typeof record === "object" &&
      (record.stage === "admitted" || record.stage === "completed") &&
      record.digest_content_digest !== undefined,
  );
  return lastRelease?.stage === "completed" &&
    lastRelease.digest_content_digest === digest &&
    SKIPPABLE_OUTCOMES.has(lastRelease.outcome)
    ? lastRelease
    : null;
}

async function readLiveSourceRevision(siteConfig, fetchUrl) {
  try {
    const url = urlFor(siteConfig.origins[siteConfig.site].production, LAYOUT.descriptor);
    const parsed = parseDescriptorObject(await fetchUrl(url));
    return parsed?.site === siteConfig.site && SHA1.test(parsed.source_revision)
      ? parsed.source_revision
      : null;
  } catch {
    return null;
  }
}

function readHeadRevision(repoRoot, gitEnv) {
  try {
    return createGit(repoRoot, { env: gitEnv }).run(["rev-parse", "HEAD"]).trim();
  } catch {
    return null;
  }
}

export async function evaluateSchedulePreflight({
  eventName = "",
  repoRoot = ".",
  remote = "origin",
  descriptorUrl = "",
  fetchUrl = defaultFetchUrl,
  readAdmissionState,
  now = () => new Date(),
  gitEnv = process.env,
} = {}) {
  const checkedAt = now().toISOString();
  const base = {
    checked_at: checkedAt,
    event_name: eventName,
    model_tokens_spent: 0,
  };

  if (eventName !== "schedule") {
    return {
      ...base,
      should_run: true,
      reason: "event_requires_generation",
    };
  }

  let siteConfig;
  let records;
  try {
    siteConfig = readSiteConfig(repoRoot);
    if (typeof readAdmissionState === "function") {
      const state = await readAdmissionState();
      records = state?.records;
    } else {
      const admission = createAdmission({
        repoRoot,
        remote,
        config: siteConfig,
        consumer: siteConfig.site,
        fetchUrl,
        gitEnv,
      });
      const state = await admission.readState();
      records = state?.records;
    }
    if (!Array.isArray(records)) {
      throw new Error("admission records unavailable");
    }
  } catch {
    return {
      ...base,
      should_run: true,
      reason: "admission_state_unavailable",
    };
  }

  for (const [key, record] of latestByKey(records)) {
    if (record.stage === "invoked") {
      return {
        ...base,
        should_run: true,
        reason: "unresolved_invocation_present",
        unresolved_admission_key: key,
      };
    }
  }

  const targetUrl =
    descriptorUrl ||
    urlFor(siteConfig.origins.SentryDigest.production, LAYOUT.descriptor);

  let descriptor;
  try {
    const response = await fetchUrl(targetUrl);
    descriptor = parseLiveDigestDescriptor(response);
  } catch {
    descriptor = null;
  }
  if (!descriptor) {
    return {
      ...base,
      should_run: true,
      reason: "digest_descriptor_unavailable",
    };
  }

  const matched = findSkippableRelease(records, descriptor.digest_content_digest);
  if (matched) {
    const liveRevision = await readLiveSourceRevision(siteConfig, fetchUrl);
    if (!liveRevision || liveRevision !== readHeadRevision(repoRoot, gitEnv)) {
      return {
        ...base,
        should_run: true,
        reason: liveRevision ? "live_release_not_current" : "live_release_unavailable",
        release_key: descriptor.release_key,
        digest_content_digest: descriptor.digest_content_digest,
      };
    }
    return {
      ...base,
      should_run: false,
      reason: "digest_already_completed",
      release_key: descriptor.release_key,
      digest_content_digest: descriptor.digest_content_digest,
      matched_admission_key:
        typeof matched.admission_key === "string" ? matched.admission_key : "",
      matched_outcome: matched.outcome,
      live_source_revision: liveRevision,
    };
  }

  return {
    ...base,
    should_run: true,
    reason: "digest_unprocessed",
    release_key: descriptor.release_key,
    digest_content_digest: descriptor.digest_content_digest,
  };
}

export function formatStepSummaryReceipt(decision) {
  return [
    "## Scheduled backup preflight",
    "",
    "Skipped report generation (`0` model tokens spent): the current SentryDigest production release has already been processed and SentryInsight serves the current commit.",
    "",
    `- **Checked at (UTC):** \`${decision.checked_at}\``,
    `- **Decision:** \`should_run=false\` (\`${decision.reason}\`)`,
    `- **SentryDigest release key:** \`${decision.release_key}\``,
    `- **Digest content digest:** \`${decision.digest_content_digest}\``,
    `- **Matched admission key:** \`${decision.matched_admission_key}\``,
    `- **Matched outcome:** \`${decision.matched_outcome}\``,
    `- **Live source revision:** \`${decision.live_source_revision}\``,
    "",
  ].join("\n");
}

export function parseCliArgs(argv, env = process.env) {
  const parsed = {
    eventName: env.GITHUB_EVENT_NAME ?? "",
    repoRoot: ".",
    remote: "origin",
    descriptorUrl: env.SENTRYINSIGHT_DESCRIPTOR_URL ?? "",
    githubOutput: env.GITHUB_OUTPUT ?? "",
    stepSummary: env.GITHUB_STEP_SUMMARY ?? "",
  };
  for (let i = 0; i < argv.length; i += 2) {
    const flag = argv[i];
    const value = argv[i + 1];
    if (!flag?.startsWith("--") || value === undefined) {
      throw new Error(`Invalid CLI argument: ${flag ?? ""}`);
    }
    switch (flag) {
      case "--event-name":
        parsed.eventName = value;
        break;
      case "--repo-root":
        parsed.repoRoot = value;
        break;
      case "--remote":
        parsed.remote = value;
        break;
      case "--descriptor-url":
        parsed.descriptorUrl = value;
        break;
      case "--github-output":
        parsed.githubOutput = value;
        break;
      case "--step-summary":
        parsed.stepSummary = value;
        break;
      default:
        throw new Error(`Unknown CLI flag: ${flag}`);
    }
  }
  return parsed;
}

export async function runCli({
  argv = process.argv.slice(2),
  env = process.env,
  stdout = process.stdout,
  fetchUrl = defaultFetchUrl,
  readAdmissionState,
  now = () => new Date(),
} = {}) {
  const options = parseCliArgs(argv, env);
  const decision = await evaluateSchedulePreflight({
    eventName: options.eventName,
    repoRoot: path.resolve(options.repoRoot),
    remote: options.remote,
    descriptorUrl: options.descriptorUrl,
    fetchUrl,
    readAdmissionState,
    now,
    gitEnv: env,
  });

  stdout.write(`${JSON.stringify(decision)}\n`);

  if (options.githubOutput) {
    fs.appendFileSync(
      options.githubOutput,
      `should_run=${decision.should_run ? "true" : "false"}\nreason=${decision.reason}\n`,
      "utf8",
    );
  }

  if (options.stepSummary && decision.should_run === false) {
    fs.appendFileSync(
      options.stepSummary,
      formatStepSummaryReceipt(decision),
      "utf8",
    );
  }

  return decision;
}

const isDirectExecution =
  process.argv[1] &&
  import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href;

if (isDirectExecution) {
  runCli().catch((error) => {
    process.stderr.write(
      `schedule preflight error: ${error instanceof Error ? error.message : String(error)}\n`,
    );
    process.exitCode = 1;
  });
}
