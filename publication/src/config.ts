import fs from "node:fs";
import path from "node:path";
import { Effect, Predicate, Schema } from "effect";

import { SiteConfigError } from "./errors";
import { runEffectSync } from "./runtime";

export const SITES = ["SentryDigest", "SentryInsight", "GRCInsight"] as const;
export type SiteName = (typeof SITES)[number];
export const OWNER = "ricomanifesto";
export const ARTIFACT_BRANCH = "vercel-production";
const PUBLICATION_STATES = new Set([
  "disabled/off",
  "prepare/off",
  "prepare/on",
  "active/on",
]);

export const SiteNameSchema = Schema.Literals(SITES);
export const EmittedOriginKindSchema = Schema.Literals(["legacy", "production"]);
export const PublicationModeKindSchema = Schema.Literals(["disabled", "prepare", "active"]);
export const ProofKindSchema = Schema.Literals(["off", "on"]);

export const SiteOriginsEntrySchema = Schema.Struct({
  legacy: Schema.String,
  production: Schema.String,
  emitted: EmittedOriginKindSchema,
});

export const PublicationStateSchema = Schema.Struct({
  mode: PublicationModeKindSchema,
  proof: ProofKindSchema,
});

export const ProofSamplesSchema = Schema.Struct({
  machine_endpoint: Schema.String,
  sitemap: Schema.String,
  asset: Schema.String,
  dated_archive: Schema.String,
});

export const ConsumerConfigSchema = Schema.Struct({
  name: SiteNameSchema,
  repository: Schema.String,
  event_type: Schema.Literal("sentrydigest-updated"),
});

export const SiteConfigSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  site: SiteNameSchema,
  repository: Schema.String,
  origins: Schema.Struct({
    SentryDigest: SiteOriginsEntrySchema,
    SentryInsight: SiteOriginsEntrySchema,
    GRCInsight: SiteOriginsEntrySchema,
  }),
  publication: PublicationStateSchema,
  artifact_branch: Schema.Literal(ARTIFACT_BRANCH),
  state_branch: Schema.String,
  payload_builder: Schema.Array(Schema.String),
  proof_samples: ProofSamplesSchema,
  consumers: Schema.optional(Schema.Array(ConsumerConfigSchema)),
});

export type SiteOriginsEntry = typeof SiteOriginsEntrySchema["Type"];
export type PublicationState = typeof PublicationStateSchema["Type"];
export type ProofSamples = typeof ProofSamplesSchema["Type"];
export type ConsumerConfig = typeof ConsumerConfigSchema["Type"];
export type SiteConfig = typeof SiteConfigSchema["Type"];

const decodeSiteConfigRaw = Schema.decodeUnknownEffect(SiteConfigSchema);

function failConfig(message: string): SiteConfigError {
  return new SiteConfigError({
    message: `publication site configuration: ${message}`,
  });
}

const parseOriginEffect = Effect.fnUntraced(function*(
  value: unknown,
  label: string,
): Effect.fn.Return<URL, SiteConfigError> {
  if (typeof value !== "string") {
    return yield* failConfig(`${label} ${JSON.stringify(value)} is not a URL`);
  }
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return yield* failConfig(`${label} ${JSON.stringify(value)} is not a URL`);
  }
  if (url.href !== value) {
    return yield* failConfig(`${label} ${value} must be written in canonical form`);
  }
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.port ||
    url.search ||
    url.hash
  ) {
    return yield* failConfig(
      `${label} ${value} must be plain https without credentials, port, query or fragment`,
    );
  }
  return url;
});

const checkProductionOriginEffect = Effect.fnUntraced(function*(
  site: SiteName,
  value: unknown,
): Effect.fn.Return<void, SiteConfigError> {
  const label = `${site} production origin`;
  const url = yield* parseOriginEffect(value, label);
  if (url.pathname !== "/") {
    return yield* failConfig(`${label} ${String(value)} must serve from the host root`);
  }
  const host = url.hostname;
  if (
    host === "localhost" ||
    /^[\d.]+$/.test(host) ||
    host.includes(":") ||
    !host.includes(".")
  ) {
    return yield* failConfig(`${label} ${String(value)} is a local address`);
  }
  if (
    /(^|\.)(vercel\.app|github\.io|vercel\.sh|now\.sh)$/.test(host) ||
    host.endsWith(".localhost")
  ) {
    return yield* failConfig(
      `${label} ${String(value)} is a preview or legacy hosting domain`,
    );
  }
});

const checkLegacyOriginEffect = Effect.fnUntraced(function*(
  site: SiteName,
  value: unknown,
): Effect.fn.Return<void, SiteConfigError> {
  const expected = `https://${OWNER}.github.io/${site}/`;
  if (value !== expected) {
    return yield* failConfig(`${site} legacy origin must be ${expected}`);
  }
});

export const loadSiteConfigEffect = Effect.fnUntraced(function*(
  input: string | unknown,
): Effect.fn.Return<Readonly<SiteConfig>, SiteConfigError> {
  let raw: unknown;
  if (typeof input === "string") {
    try {
      raw = JSON.parse(input);
    } catch (error) {
      return yield* failConfig(
        error instanceof Error ? error.message : "invalid JSON",
      );
    }
  } else {
    raw = structuredClone(input);
  }
  if (!Predicate.isObject(raw)) {
    return yield* failConfig("must be an object");
  }
  const config = raw as Record<string, unknown>;
  if (config.schema_version !== 1) {
    return yield* failConfig("schema_version must be 1");
  }
  if (typeof config.site !== "string" || !(SITES as ReadonlyArray<string>).includes(config.site)) {
    return yield* failConfig(`site must be one of ${SITES.join(", ")}`);
  }
  if (config.repository !== `${OWNER}/${config.site}`) {
    return yield* failConfig(`repository must be ${OWNER}/${config.site}`);
  }
  const originsMap = Predicate.isObject(config.origins)
    ? (config.origins as Record<string, unknown>)
    : undefined;
  for (const site of SITES) {
    const origins = originsMap && Predicate.isObject(originsMap[site])
      ? (originsMap[site] as Record<string, unknown>)
      : undefined;
    if (!origins) {
      return yield* failConfig(`origins.${site} is required`);
    }
    yield* checkLegacyOriginEffect(site, origins.legacy);
    yield* checkProductionOriginEffect(site, origins.production);
    if (origins.emitted !== "legacy" && origins.emitted !== "production") {
      return yield* failConfig(`origins.${site}.emitted must be legacy or production`);
    }
  }
  const pub = Predicate.isObject(config.publication)
    ? (config.publication as Record<string, unknown>)
    : undefined;
  const state = `${String(pub?.mode)}/${String(pub?.proof)}`;
  if (!PUBLICATION_STATES.has(state)) {
    return yield* failConfig(
      `publication state ${state} is not one of ${[...PUBLICATION_STATES].join(", ")}`,
    );
  }
  if (config.artifact_branch !== ARTIFACT_BRANCH) {
    return yield* failConfig(`artifact branch must be ${ARTIFACT_BRANCH}`);
  }
  const stateBranch = typeof config.state_branch === "string" ? config.state_branch : "";
  if (
    !/^[a-z][a-z0-9-]*$/.test(stateBranch) ||
    stateBranch === ARTIFACT_BRANCH ||
    stateBranch === "main"
  ) {
    return yield* failConfig("state branch must be a dedicated branch name");
  }
  if (!Array.isArray(config.payload_builder) || config.payload_builder.length === 0) {
    return yield* failConfig("payload_builder is required");
  }
  const samples = Predicate.isObject(config.proof_samples)
    ? (config.proof_samples as Record<string, unknown>)
    : undefined;
  for (const key of ["machine_endpoint", "sitemap", "asset", "dated_archive"] as const) {
    if (typeof samples?.[key] !== "string") {
      return yield* failConfig(`proof_samples.${key} is required`);
    }
  }
  try {
    new RegExp(samples!.dated_archive as string);
  } catch (error) {
    return yield* failConfig(
      error instanceof Error ? error.message : "proof_samples.dated_archive is not a valid regex",
    );
  }
  const consumers = config.consumers;
  if (consumers !== undefined) {
    if (!Array.isArray(consumers)) {
      return yield* failConfig("consumers must be an array");
    }
    for (const consumer of consumers) {
      const entry = Predicate.isObject(consumer)
        ? (consumer as Record<string, unknown>)
        : undefined;
      if (
        !entry ||
        typeof entry.name !== "string" ||
        !(SITES as ReadonlyArray<string>).includes(entry.name) ||
        entry.repository !== `${OWNER}/${entry.name}` ||
        entry.event_type !== "sentrydigest-updated"
      ) {
        return yield* failConfig(
          `consumer ${JSON.stringify(consumer)} is not an accepted downstream site`,
        );
      }
    }
  }
  const decoded = yield* decodeSiteConfigRaw(config).pipe(
    Effect.mapError((error) => failConfig(error.message)),
  );
  return Object.freeze(decoded);
});

export function loadSiteConfig(input: string | unknown): Readonly<SiteConfig> {
  return runEffectSync(loadSiteConfigEffect(input));
}

export function readSiteConfig(repoRoot: string): Readonly<SiteConfig> {
  return loadSiteConfig(
    fs.readFileSync(path.join(repoRoot, "publication", "site.json"), "utf8"),
  );
}

export function acceptedOrigins(
  config: Readonly<SiteConfig>,
  site: SiteName,
): [string, string] {
  const origins = config.origins[site];
  return [origins.legacy, origins.production];
}

export function emittedOrigin(config: Readonly<SiteConfig>, site: SiteName): string {
  const origins = config.origins[site];
  return origins[origins.emitted];
}
