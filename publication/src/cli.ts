import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Effect } from "effect";

import {
  CreateAdmissionOptions,
  createAdmission,
  findAdmissionReport,
} from "./admission";
import { canonicalJson, sha256 } from "./canonical";
import { runCommand } from "./command";
import {
  ConsumerConfig,
  PublicationState,
  SiteConfig,
  loadSiteConfig,
  readSiteConfig,
} from "./config";
import { contentIdentityFor, digestContentAt } from "./content";
import { CliError } from "./errors";
import { GitClient, createGit } from "./git";
import type { FetchResponse } from "./proof";
import { createPublisher } from "./publisher";
import { runEffectPromise } from "./runtime";
import { PROFILE, PROFILE_SHA256 } from "./verification-budget";

const REMOTE = "origin";
const FETCH_TIMEOUT_MS = 30000;
// The largest site builds in under 20 seconds.
export const PAYLOAD_BUILD_LIMIT_MS = 120_000;
export const MAX_FETCH_BYTES = 10 * 1024 * 1024;
const REPORT_PATHS: Record<string, string> = {
  SentryInsight: "index.md",
  GRCInsight: "site/index.md",
};

export interface ParsedCliArgs {
  readonly command: string | undefined;
  readonly options: Record<string, string | undefined> & {
    readonly consumer: Array<string>;
  };
}

export function parseArgs(argv: ReadonlyArray<string>): ParsedCliArgs {
  const [command, ...rest] = argv;
  const options: Record<string, unknown> & { consumer: Array<string> } = {
    consumer: [],
  };
  for (let index = 0; index < rest.length; index += 2) {
    const name = rest[index];
    const value = rest[index + 1];
    if (!name?.startsWith("--") || value === undefined) {
      throw new CliError({
        message: `usage: cli.js <command> --option value ...; bad argument ${name}`,
      });
    }
    const key = name.slice(2).replace(/-/g, "_");
    if (key === "consumer") options.consumer.push(value);
    else options[key] = value;
  }
  return {
    command,
    options: options as ParsedCliArgs["options"],
  };
}

async function readBoundedResponseBuffer(
  response: Pick<Response, "body" | "headers" | "arrayBuffer">,
  url: string,
  maxBytes: number,
): Promise<Buffer> {
  const contentLength = response.headers?.get?.("content-length");
  if (contentLength !== null && contentLength !== undefined && Number(contentLength) > maxBytes) {
    if (response.body) {
      await response.body.cancel().catch(() => {});
    }
    throw new CliError({
      message: `response from ${url} exceeded ${maxBytes} bytes`,
    });
  }
  if (!response.body) {
    const fallback = Buffer.from(await response.arrayBuffer());
    if (fallback.byteLength > maxBytes) {
      throw new CliError({
        message: `response from ${url} exceeded ${maxBytes} bytes`,
      });
    }
    return fallback;
  }
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) {
        return Buffer.concat(chunks, total);
      }
      if (value.byteLength > maxBytes - total) {
        throw new CliError({
          message: `response from ${url} exceeded ${maxBytes} bytes`,
        });
      }
      chunks.push(value);
      total += value.byteLength;
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function fetchUrl(
  url: string,
  options: {
    readonly maxBytes?: number;
    readonly timeoutMs?: number;
    readonly fetchImpl?: typeof fetch;
  } = {},
): Promise<FetchResponse> {
  const maxBytes = options.maxBytes ?? MAX_FETCH_BYTES;
  // A caller with less time left can shorten a request but not extend it.
  const timeoutMs = Math.min(options.timeoutMs ?? FETCH_TIMEOUT_MS, FETCH_TIMEOUT_MS);
  const fetchImpl = options.fetchImpl ?? fetch;
  const response = await fetchImpl(url, {
    redirect: "manual",
    signal: AbortSignal.timeout(timeoutMs),
  });
  return {
    status: response.status,
    headers: response.headers,
    body: await readBoundedResponseBuffer(response, url, maxBytes),
  };
}

// Containers may mount a checkout owned by the runner. Trust just this
// checkout for local Git reads without passing through publisher credentials.
export function payloadEnvironment(repoRoot: string): NodeJS.ProcessEnv {
  return {
    PATH: process.env.PATH,
    GIT_CONFIG_COUNT: "1",
    GIT_CONFIG_KEY_0: "safe.directory",
    GIT_CONFIG_VALUE_0: repoRoot,
  };
}

function buildPayloadWith(
  config: Readonly<SiteConfig>,
  repoRoot: string,
  scratchDirs: Array<string>,
) {
  return async ({ sourceRevision }: { readonly sourceRevision: string }) => {
    const scratch = fs.mkdtempSync(
      path.join(os.tmpdir(), "publication-payload-"),
    );
    scratchDirs.push(scratch);
    const [program, ...args] = config.payload_builder;
    const result = runCommand(
      program,
      [
        ...args,
        "--source",
        repoRoot,
        "--revision",
        sourceRevision,
        "--output",
        path.join(scratch, "store"),
        "--receipts",
        path.join(scratch, "receipts"),
      ],
      {
        name: "payload build",
        timeoutMs: PAYLOAD_BUILD_LIMIT_MS,
        cwd: repoRoot,
        env: payloadEnvironment(repoRoot),
      },
    );
    if (result.status !== 0) {
      throw new CliError({
        message: `payload build failed: ${result.stderr.toString("utf8").trim().split("\n").slice(-3).join(" | ")}`,
      });
    }
    const pointer = JSON.parse(
      fs.readFileSync(path.join(scratch, "store", "current.json"), "utf8"),
    ) as { build: string };
    const payloadDir = path.join(scratch, "store", pointer.build, "artifact");
    return {
      payloadDir,
      contentIdentity: contentIdentityFor({
        site: config.site,
        payloadDir,
        repoRoot,
      }),
    };
  };
}

function mainHeadPublication(git: GitClient): PublicationState {
  git.run([
    "fetch",
    "--quiet",
    "--no-tags",
    REMOTE,
    "+refs/heads/main:refs/publication/remote/main",
  ]);
  const text = git.showFile(
    "refs/publication/remote/main",
    "publication/site.json",
    { encoding: "utf8" },
  );
  if (!text) return { mode: "disabled", proof: "off" };
  return loadSiteConfig(text).publication;
}

async function dispatchRelease(
  consumer: ConsumerConfig,
  payload: Record<string, unknown>,
): Promise<void> {
  const token = process.env.REPO_ACCESS_TOKEN;
  if (!token) {
    throw new CliError({
      message: "REPO_ACCESS_TOKEN is not available for the downstream dispatch",
    });
  }
  const response = await fetch(
    `https://api.github.com/repos/${consumer.repository}/dispatches`,
    {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: JSON.stringify({
        event_type: consumer.event_type,
        client_payload: payload,
      }),
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    },
  );
  if (response.status !== 204) {
    throw new CliError({
      message: `dispatch to ${consumer.repository} returned ${response.status}`,
    });
  }
}

export function writeOutputs(values: Record<string, unknown>): void {
  const lines = Object.entries(values)
    .filter(
      ([, value]) =>
        value !== undefined && value !== null && typeof value !== "object",
    )
    .map(([key, value]) => `${key}=${String(value).replace(/\n/g, " ")}`);
  if (process.env.GITHUB_OUTPUT) {
    fs.appendFileSync(process.env.GITHUB_OUTPUT, `${lines.join("\n")}\n`);
  }
  if (process.env.GITHUB_STEP_SUMMARY) {
    fs.appendFileSync(
      process.env.GITHUB_STEP_SUMMARY,
      `### Publication\n\n${lines.map((line) => `- \`${line}\``).join("\n")}\n`,
    );
  }
  process.stdout.write(`${JSON.stringify(values)}\n`);
}

function readBillingEvidenceFile(filePath: string): unknown {
  const fd = fs.openSync(
    filePath,
    fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK,
  );
  try {
    const info = fs.fstatSync(fd);
    if (!info.isFile() || info.size > 4096) {
      throw new CliError({ message: "verification evidence unavailable" });
    }
    const raw = fs.readFileSync(fd);
    if (raw.length > 4096) {
      throw new CliError({ message: "verification evidence unavailable" });
    }
    return JSON.parse(raw.toString("utf8"));
  } finally {
    fs.closeSync(fd);
  }
}

export interface RunCliOptions {
  readonly argv?: ReadonlyArray<string>;
  readonly repoRoot?: string;
  readonly makeAdmission?: (
    options: CreateAdmissionOptions,
  ) => ReturnType<typeof createAdmission>;
}

const ADMISSION_COMMANDS = new Set([
  "admit",
  "invoked",
  "complete",
  "request-reserve",
  "request-finish",
  "repair-reserve",
  "repair-finish",
  "verification-reserve",
  "verification-triage",
  "verification-report",
]);

export function runCli(cliOptions: RunCliOptions = {}): Promise<void> {
  const argv = cliOptions.argv ?? process.argv.slice(2);
  const repoRoot = cliOptions.repoRoot ?? path.resolve(__dirname, "..", "..");
  const makeAdmission = cliOptions.makeAdmission ?? createAdmission;

  return runEffectPromise(
    Effect.scoped(
      Effect.gen(function*() {
        const { command, options } = parseArgs(argv);
        if (!command) {
          return yield* new CliError({ message: "unknown command undefined" });
        }
        const config = readSiteConfig(repoRoot);
        const git = createGit(repoRoot);

        if (command.startsWith("verification-")) {
          if (
            config.site !== "SentryInsight" ||
            git.run(["rev-parse", "HEAD"]).trim() !== options.revision
          ) {
            return yield* new CliError({
              message: "verification source revision mismatch",
            });
          }
          if (command === "verification-profile") {
            process.stdout.write(
              `${JSON.stringify({ profile: PROFILE, sha256: PROFILE_SHA256 })}\n`,
            );
            return;
          }
        }

        if (ADMISSION_COMMANDS.has(command)) {
          const admission = makeAdmission({
            repoRoot,
            remote: REMOTE,
            config,
            consumer: config.site,
            git,
            fetchUrl,
            findRecoveredReport: async (key, admitted) => {
              git.run([
                "fetch",
                "--quiet",
                "--no-tags",
                REMOTE,
                "+refs/heads/main:refs/publication/remote/main",
              ]);
              return Boolean(
                findAdmissionReport({
                  git,
                  ref: "refs/publication/remote/main",
                  key,
                  feedUrl:
                    typeof admitted.feed_url === "string"
                      ? admitted.feed_url
                      : undefined,
                  reportPath: REPORT_PATHS[config.site],
                }),
              );
            },
          });

          if (command.startsWith("verification-")) {
            const args = {
              admissionKey: options.key || "",
              runId: options.run_id || "",
              revision: options.revision || "",
              runAttempt: options.run_attempt || "",
            };
            const result = yield* Effect.tryPromise({
              try: async () => {
                if (command === "verification-reserve") {
                  const evidence = readBillingEvidenceFile(
                    options.billing_evidence || "",
                  );
                  if (
                    sha256(canonicalJson(evidence)) !== options.evidence_sha256
                  ) {
                    throw new CliError({
                      message: "verification evidence changed",
                    });
                  }
                  return admission.reserveVerification({ ...args, evidence });
                }
                if (command === "verification-triage") {
                  return admission.claimVerificationTriage({
                    ...args,
                    slot: Number(options.slot),
                    requestSha256: options.request_sha256 || "",
                  });
                }
                return admission.assertVerificationReport(args);
              },
              catch: (error) => error,
            });
            process.stdout.write(`${JSON.stringify(result)}\n`);
            return;
          }

          if (command === "request-reserve" || command === "request-finish") {
            if (git.run(["rev-parse", "HEAD"]).trim() !== options.revision) {
              return yield* new CliError({
                message: "request source revision mismatch",
              });
            }
            const args = {
              admissionKey: options.key || "",
              runId: options.run_id || "",
              revision: options.revision || "",
              requestSha256: options.request_sha256 || "",
              limit: Number(options.limit),
            };
            const result = yield* Effect.tryPromise({
              try: async (): Promise<unknown> =>
                command === "request-reserve"
                  ? admission.reserveRequest(args)
                  : admission.finishRequest({
                      ...args,
                      attempt: Number(options.attempt),
                      token: options.token || "",
                      disposition: options.disposition || "",
                      retryAfterSeconds: Number(options.retry_after),
                    }),
              catch: (error) => error,
            });
            // Do not copy opaque reservation handles into Actions outputs or step summaries.
            process.stdout.write(`${JSON.stringify(result)}\n`);
            return;
          }

          if (command === "repair-reserve" || command === "repair-finish") {
            if (git.run(["rev-parse", "HEAD"]).trim() !== options.revision) {
              return yield* new CliError({
                message: "repair source revision mismatch",
              });
            }
            const args = {
              admissionKey: options.key || "",
              runId: options.run_id || "",
              revision: options.revision || "",
              requestSha256: options.request_sha256 || "",
              maxRepairs: Number(options.max_repairs),
            };
            const result = yield* Effect.tryPromise({
              try: async (): Promise<unknown> =>
                command === "repair-reserve"
                  ? admission.reserveRepair(args)
                  : admission.finishRepair({
                      ...args,
                      slot: Number(options.slot),
                      token: options.token || "",
                      disposition: options.disposition || "",
                      retryAfterSeconds: Number(options.retry_after),
                    }),
              catch: (error) => error,
            });
            process.stdout.write(`${JSON.stringify(result)}\n`);
            return;
          }

          if (command === "admit") {
            const eventDoc = JSON.parse(
              fs.readFileSync(options.event_path || "", "utf8"),
            ) as { client_payload?: unknown };
            const payload = eventDoc.client_payload ?? null;
            const decision = yield* Effect.tryPromise({
              try: () =>
                admission.admit({
                  eventName: options.event_name || "",
                  payload,
                  runId: options.run_id || "",
                  runAttempt: options.run_attempt || "",
                  readmit: options.readmit === "true",
                }),
              catch: (error) => error,
            });
            writeOutputs(decision);
            process.exitCode = Number(decision.exit_code ?? 0);
            return;
          }

          const recorded = yield* Effect.tryPromise({
            try: async () => {
              if (command === "invoked") {
                await admission.invoked({
                  admissionKey: options.key || "",
                  runId: options.run_id || "",
                  handle: options.handle,
                });
                return command;
              }
              return admission.complete({
                admissionKey: options.key || "",
                runId: options.run_id || "",
                outcome: options.outcome || "",
                binding: options.binding,
              });
            },
            catch: (error) => error,
          });
          writeOutputs({ recorded, admission_key: options.key });
          return;
        }

        if (command === "authority") {
          writeOutputs({ mode: mainHeadPublication(git).mode });
          return;
        }

        // Acquire a scoped scratch-directory registry so every payload build
        // scratch directory is cleaned up when this CLI scope closes.
        const scratchDirs = yield* Effect.acquireRelease(
          Effect.sync(() => [] as Array<string>),
          (dirs) =>
            Effect.sync(() => {
              for (const dir of dirs) {
                fs.rmSync(dir, { recursive: true, force: true });
              }
            }),
        );

        const buildPayload = buildPayloadWith(config, repoRoot, scratchDirs);
        const publisher = createPublisher({
          repoRoot,
          remote: REMOTE,
          config,
          git,
          buildPayload,
          fetchUrl,
          dispatch: dispatchRelease,
          readMainHeadPublication: async () => mainHeadPublication(git),
          contentIdentityAt: async (revision) =>
            digestContentAt(git, repoRoot, revision),
          log: (message) => process.stderr.write(`${message}\n`),
        });

        const result = yield* Effect.tryPromise({
          try: async (): Promise<Record<string, unknown>> => {
            if (command === "publish") {
              return publisher.publish({
                sourceRevision: options.source || "",
              });
            }
            if (command === "resume") return publisher.resume();
            if (command === "rollback") {
              return publisher.rollback({
                targetReleaseKey: options.target || "",
                reason: options.reason || "",
              });
            }
            if (command === "resolve") {
              return publisher.resolve({
                releaseKey: options.release || "",
                attestation: options.attestation || "",
              });
            }
            if (command === "seed") {
              const consumers = Object.fromEntries(
                options.consumer.map((pair) => pair.split("=")),
              );
              return publisher.seed({
                consumers,
                attestation: options.attestation || "",
              });
            }
            throw new CliError({ message: `unknown command ${command}` });
          },
          catch: (error) => error,
        });

        const tip = (result.tip as Record<string, unknown> | undefined) || {};
        writeOutputs({
          outcome: result.outcome ?? tip.outcome,
          release_key: result.release_key,
          release_ref: result.release_ref,
          reason: result.reason,
          tip_outcome: tip.outcome,
        });
        if (result.outcome === "rejected") process.exitCode = 1;
      }),
    ),
  );
}
