import { Effect, Schema } from "effect";

import {
  InventoryFileEntry,
  SHA1_PATTERN,
  SHA256_PATTERN,
  Sha1HexSchema,
  Sha256HexSchema,
  canonicalJson,
  inventoryDigest,
  sha256,
} from "./canonical";
import { PublicationState, PublicationStateSchema, SiteConfig, SiteNameSchema, emittedOrigin } from "./config";
import { DescriptorError } from "./errors";
import { runEffectSync } from "./runtime";

export const LAYOUT = Object.freeze({
  payloadPrefix: "site/",
  descriptor: "_release/descriptor.json",
  receipt: "_release/build-receipt.json",
  listing: "_release/served-inventory.txt",
  adapter: "_publication/build.js",
  providerConfig: "vercel.json",
});

export const SHA1 = SHA1_PATTERN;
export const SHA256 = SHA256_PATTERN;

export const ReleaseKindSchema = Schema.Literals(["release", "rollback"]);
export type ReleaseKind = typeof ReleaseKindSchema["Type"];

export const ReleaseDescriptorSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  site: SiteNameSchema,
  release_key: Sha256HexSchema,
  kind: ReleaseKindSchema,
  rollback_of: Schema.optional(Sha256HexSchema),
  reason: Schema.optional(Schema.String),
  source_revision: Sha1HexSchema,
  source_committed_at: Schema.String,
  publication_mode: PublicationStateSchema,
  payload_digest: Sha256HexSchema,
  payload_file_count: Schema.Int.check(Schema.isGreaterThanOrEqualTo(1)),
  payload_byte_total: Schema.Int.check(Schema.isGreaterThanOrEqualTo(0)),
  content_identity: Schema.Record(Schema.String, Schema.Unknown),
  expected_origin: Schema.String,
  expected_repository: Schema.String,
  descriptor_path: Schema.String,
});

export type ReleaseDescriptor = typeof ReleaseDescriptorSchema["Type"];

const decodeDescriptorSchema = Schema.decodeUnknownEffect(ReleaseDescriptorSchema);

export function releaseKeyOf(params: {
  readonly site: string;
  readonly kind: string;
  readonly sourceRevision: string;
  readonly payloadDigest: string;
  readonly rollbackOf?: string;
}): string {
  return sha256(
    JSON.stringify([
      params.site,
      params.kind,
      params.sourceRevision,
      params.payloadDigest,
      params.rollbackOf || "",
    ]),
  );
}

export interface BuildDescriptorInput {
  readonly config: Readonly<SiteConfig>;
  readonly kind: string;
  readonly sourceRevision: string;
  readonly sourceCommittedAt: string;
  readonly publicationMode: PublicationState;
  readonly payloadEntries: ReadonlyArray<InventoryFileEntry>;
  readonly contentIdentity: Record<string, unknown>;
  readonly rollbackOf?: string;
  readonly reason?: string;
}

export interface BuiltDescriptor {
  readonly descriptor: ReleaseDescriptor;
  readonly bytes: Buffer;
  readonly releaseKey: string;
  readonly payloadDigest: string;
}

export const buildDescriptorEffect = Effect.fnUntraced(function*(
  input: BuildDescriptorInput,
): Effect.fn.Return<BuiltDescriptor, DescriptorError> {
  const {
    config,
    kind,
    sourceRevision,
    sourceCommittedAt,
    publicationMode,
    payloadEntries,
    contentIdentity,
    rollbackOf = "",
    reason = "",
  } = input;
  if (kind !== "release" && kind !== "rollback") {
    return yield* new DescriptorError({
      message: `release kind ${kind} is not release or rollback`,
    });
  }
  if (kind === "rollback" && !SHA256.test(rollbackOf)) {
    return yield* new DescriptorError({
      message: "a rollback needs rollback_of naming the target release key",
    });
  }
  if (kind === "release" && (rollbackOf || reason)) {
    return yield* new DescriptorError({
      message: "only a rollback carries rollback_of and reason",
    });
  }
  if (!SHA1.test(sourceRevision)) {
    return yield* new DescriptorError({
      message: "source revision must be a full commit id",
    });
  }
  if (payloadEntries.length === 0) {
    return yield* new DescriptorError({ message: "payload is empty" });
  }
  if (
    payloadEntries.some(
      (entry) =>
        entry.path.startsWith("_release/") ||
        entry.path.startsWith("_publication/"),
    )
  ) {
    return yield* new DescriptorError({
      message: "payload must not use the reserved release paths",
    });
  }
  const payloadDigest = inventoryDigest(payloadEntries);
  const releaseKey = releaseKeyOf({
    site: config.site,
    kind,
    sourceRevision,
    payloadDigest,
    rollbackOf,
  });
  const descriptorRaw: Record<string, unknown> = {
    schema_version: 1,
    site: config.site,
    release_key: releaseKey,
    kind,
    rollback_of: kind === "rollback" ? rollbackOf : undefined,
    reason: kind === "rollback" ? reason : undefined,
    source_revision: sourceRevision,
    source_committed_at: sourceCommittedAt,
    publication_mode: {
      mode: publicationMode.mode,
      proof: publicationMode.proof,
    },
    payload_digest: payloadDigest,
    payload_file_count: payloadEntries.length,
    payload_byte_total: payloadEntries.reduce(
      (total, entry) => total + entry.bytes,
      0,
    ),
    content_identity: contentIdentity,
    expected_origin: config.origins[config.site].production,
    expected_repository: config.repository,
    descriptor_path: LAYOUT.descriptor,
  };
  const descriptor = yield* decodeDescriptorSchema(descriptorRaw).pipe(
    Effect.mapError(() => new DescriptorError({ message: "release descriptor is malformed" })),
  );
  return {
    descriptor,
    bytes: Buffer.from(canonicalJson(descriptor)),
    releaseKey,
    payloadDigest,
  };
});

export function buildDescriptor(input: BuildDescriptorInput): BuiltDescriptor {
  return runEffectSync(buildDescriptorEffect(input));
}

export const parseDescriptorEffect = Effect.fnUntraced(function*(
  bytes: Buffer | string,
): Effect.fn.Return<ReleaseDescriptor, DescriptorError> {
  let parsed: unknown;
  try {
    parsed = JSON.parse(Buffer.isBuffer(bytes) ? bytes.toString("utf8") : bytes);
  } catch {
    return yield* new DescriptorError({ message: "release descriptor is malformed" });
  }
  return yield* decodeDescriptorSchema(parsed).pipe(
    Effect.mapError(() => new DescriptorError({ message: "release descriptor is malformed" })),
  );
});

export function parseDescriptor(bytes: Buffer | string): ReleaseDescriptor {
  return runEffectSync(parseDescriptorEffect(bytes));
}

export { emittedOrigin };
