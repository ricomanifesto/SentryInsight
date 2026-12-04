import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { Cause, Effect, Exit, Schema } from "effect";

import { AdapterError } from "./errors";

const PAYLOAD_PREFIX = "site/";
const DESCRIPTOR = "_release/descriptor.json";
const RECEIPT = "_release/build-receipt.json";
const LISTING = "_release/served-inventory.txt";
const ADAPTER = "_publication/build.js";
const PROVIDER_CONFIG = "vercel.json";
const ARTIFACT_REF = "vercel-production";

const PRODUCTION_HEADERS = {
  "Cache-Control": "public, max-age=0, must-revalidate",
  "X-Content-Type-Options": "nosniff",
};

const CONTENT_TYPES: Record<string, string> = {
  ".json": "application/json; charset=utf-8",
  ".xml": "application/xml; charset=utf-8",
  ".webmanifest": "application/manifest+json; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
  ".txt": "text/plain; charset=utf-8",
};

const AdapterDescriptorSchema = Schema.Struct({
  schema_version: Schema.Literal(1),
  release_key: Schema.String.check(Schema.isPattern(/^[0-9a-f]{64}$/)),
  publication_mode: Schema.optional(
    Schema.Struct({
      mode: Schema.String,
      proof: Schema.String,
    }),
  ),
  payload_digest: Schema.String,
  payload_file_count: Schema.Number,
  payload_byte_total: Schema.Number,
  expected_repository: Schema.String,
  expected_origin: Schema.String,
});

const decodeAdapterDescriptor = Schema.decodeUnknownEffect(
  AdapterDescriptorSchema,
);

function failAdapter(message: string): AdapterError {
  return new AdapterError({ message });
}

function sha256(bytes: Buffer | string): string {
  return crypto.createHash("sha256").update(bytes).digest("hex");
}

function compare(left: string, right: string): number {
  return Buffer.compare(Buffer.from(left), Buffer.from(right));
}

const listFilesEffect = Effect.fnUntraced(function*(
  root: string,
): Effect.fn.Return<Array<string>, AdapterError> {
  const files: Array<string> = [];
  const visit = (
    directory: string,
    prefix: string,
  ): Effect.Effect<void, AdapterError> =>
    Effect.gen(function*() {
      for (const name of fs.readdirSync(directory)) {
        const absolute = path.join(directory, name);
        const relative = prefix ? `${prefix}/${name}` : name;
        const stats = fs.lstatSync(absolute);
        if (stats.isSymbolicLink()) {
          return yield* failAdapter(`${relative} is a symlink`);
        }
        if (stats.isDirectory()) {
          yield* visit(absolute, relative);
        } else if (stats.isFile()) {
          files.push(relative);
        } else {
          return yield* failAdapter(`${relative} is not a regular file`);
        }
      }
    });
  yield* visit(root, "");
  return files.sort(compare);
});

function inventory(entries: ReadonlyArray<{ path: string; sha256: string }>): string {
  return [...entries]
    .sort((a, b) => compare(a.path, b.path))
    .map((e) => `${e.sha256}  ${e.path}\n`)
    .join("");
}

function sortValue(item: unknown): unknown {
  if (Array.isArray(item)) return item.map(sortValue);
  if (item && typeof item === "object") {
    const obj = item as Record<string, unknown>;
    return Object.fromEntries(
      Object.keys(obj)
        .sort()
        .map((key) => [key, sortValue(obj[key])]),
    );
  }
  return item;
}

function canonicalJson(value: unknown): string {
  return `${JSON.stringify(sortValue(value), null, 2)}\n`;
}

const requireEnvEffect = Effect.fnUntraced(function*(
  env: NodeJS.ProcessEnv,
  name: string,
): Effect.fn.Return<string, AdapterError> {
  const value = env[name];
  if (!value) {
    return yield* failAdapter(
      `${name} is not set; system environment variables must be exposed to the build`,
    );
  }
  return value;
});

function routesFor(paths: ReadonlyArray<string>): Array<Record<string, unknown>> {
  const routes: Array<Record<string, unknown>> = [
    { src: "^/.*$", headers: PRODUCTION_HEADERS, continue: true },
  ];
  for (const relative of paths) {
    if (relative === "index.html") {
      routes.push({ src: "^/$", dest: "/index.html" });
    } else if (relative.endsWith("/index.html")) {
      const directory = `/${relative.slice(0, -"/index.html".length)}`;
      const escaped = directory.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      routes.push({
        src: `^${escaped}$`,
        status: 308,
        headers: { Location: `${directory}/` },
      });
      routes.push({ src: `^${escaped}/$`, dest: `/${relative}` });
    }
  }
  routes.push({ handle: "filesystem" });
  return routes;
}

function overridesFor(
  paths: ReadonlyArray<string>,
): Record<string, { readonly contentType: string }> {
  const overrides: Record<string, { readonly contentType: string }> = {};
  for (const relative of paths) {
    const type =
      relative === "LICENSE" || relative === ".nojekyll"
        ? "text/plain; charset=utf-8"
        : CONTENT_TYPES[path.extname(relative)];
    if (type) overrides[relative] = { contentType: type };
  }
  return overrides;
}

export const buildOutputEffect = Effect.fnUntraced(function*(
  root: string,
  env: NodeJS.ProcessEnv,
): Effect.fn.Return<
  {
    readonly release_key: string;
    readonly served_files: number;
    readonly production_host: string;
  },
  AdapterError
> {
  const output = path.join(root, ".vercel", "output");
  if (fs.existsSync(output)) {
    return yield* failAdapter(".vercel/output already exists");
  }

  const allFiles = yield* listFilesEffect(root);
  const treeFiles = allFiles.filter(
    (relative) =>
      !relative.startsWith(".git/") && !relative.startsWith(".vercel/"),
  );
  for (const relative of treeFiles) {
    if (
      ![DESCRIPTOR, ADAPTER, PROVIDER_CONFIG].includes(relative) &&
      !relative.startsWith(PAYLOAD_PREFIX)
    ) {
      return yield* failAdapter(
        `unexpected file ${relative} in the artifact tree`,
      );
    }
  }
  if (!treeFiles.includes(DESCRIPTOR)) {
    return yield* failAdapter(`${DESCRIPTOR} is missing`);
  }
  const descriptorBytes = fs.readFileSync(path.join(root, DESCRIPTOR));
  let rawDescriptor: unknown;
  try {
    rawDescriptor = JSON.parse(descriptorBytes.toString("utf8"));
  } catch {
    return yield* failAdapter("the release descriptor is not valid JSON");
  }
  const descriptor = yield* decodeAdapterDescriptor(rawDescriptor).pipe(
    Effect.mapError(() => failAdapter("the release descriptor is malformed")),
  );
  if (descriptor.publication_mode?.proof !== "on") {
    return yield* failAdapter(
      "publication proof is off for this release; pre-boundary releases are never deployed",
    );
  }

  const payloadPaths = treeFiles
    .filter((relative) => relative.startsWith(PAYLOAD_PREFIX))
    .map((relative) => relative.slice(PAYLOAD_PREFIX.length));
  const payloadEntries = payloadPaths.map((relative) => {
    const bytes = fs.readFileSync(
      path.join(root, PAYLOAD_PREFIX, ...relative.split("/")),
    );
    return { path: relative, sha256: sha256(bytes), bytes: bytes.length };
  });
  if (
    payloadPaths.some(
      (relative) =>
        relative.startsWith("_release/") ||
        relative.startsWith("_publication/"),
    )
  ) {
    return yield* failAdapter("the payload uses a reserved release path");
  }
  if (
    sha256(inventory(payloadEntries)) !== descriptor.payload_digest ||
    payloadEntries.length !== descriptor.payload_file_count ||
    payloadEntries.reduce((total, entry) => total + entry.bytes, 0) !==
      descriptor.payload_byte_total
  ) {
    return yield* failAdapter("the payload does not match the release descriptor");
  }

  const environment = yield* requireEnvEffect(env, "VERCEL_ENV");
  if (environment !== "production") {
    return yield* failAdapter(`environment ${environment} is not production`);
  }
  const ref = yield* requireEnvEffect(env, "VERCEL_GIT_COMMIT_REF");
  if (ref !== ARTIFACT_REF) {
    return yield* failAdapter(`ref ${ref} is not ${ARTIFACT_REF}`);
  }
  const commit = yield* requireEnvEffect(env, "VERCEL_GIT_COMMIT_SHA");
  if (!/^[0-9a-f]{40}$/.test(commit)) {
    return yield* failAdapter(`commit ${commit} is not a full commit id`);
  }
  const owner = yield* requireEnvEffect(env, "VERCEL_GIT_REPO_OWNER");
  const slug = yield* requireEnvEffect(env, "VERCEL_GIT_REPO_SLUG");
  const repository = `${owner}/${slug}`;
  if (repository !== descriptor.expected_repository) {
    return yield* failAdapter(
      `repository ${repository} is not ${descriptor.expected_repository}`,
    );
  }
  const expectedHost = new URL(descriptor.expected_origin).host;
  const productionHost = env.VERCEL_PROJECT_PRODUCTION_URL || "";
  if (productionHost && productionHost !== expectedHost) {
    return yield* failAdapter(
      `production host ${productionHost} is not ${expectedHost}`,
    );
  }

  const receipt = Buffer.from(
    canonicalJson({
      schema_version: 1,
      repository,
      git_ref: ref,
      git_commit_sha: commit,
      environment,
      production_host: productionHost || "deferred",
      release_key: descriptor.release_key,
    }),
  );
  const staticDir = path.join(output, "static");
  const write = (relative: string, bytes: Buffer | string) => {
    const target = path.join(staticDir, ...relative.split("/"));
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, bytes);
  };
  for (const relative of payloadPaths) {
    write(
      relative,
      fs.readFileSync(path.join(root, PAYLOAD_PREFIX, ...relative.split("/"))),
    );
  }
  write(DESCRIPTOR, descriptorBytes);
  write(RECEIPT, receipt);
  const listed = [
    ...payloadEntries,
    { path: DESCRIPTOR, sha256: sha256(descriptorBytes) },
    { path: RECEIPT, sha256: sha256(receipt) },
  ];
  write(LISTING, inventory(listed));

  const served = [...payloadPaths, DESCRIPTOR, RECEIPT, LISTING].sort(compare);
  fs.writeFileSync(
    path.join(output, "config.json"),
    canonicalJson({
      version: 3,
      routes: routesFor(served),
      overrides: overridesFor(served),
    }),
  );
  return {
    release_key: descriptor.release_key,
    served_files: served.length,
    production_host: productionHost || "deferred",
  };
});

function main(): void {
  const exit = Effect.runSyncExit(buildOutputEffect(process.cwd(), process.env));
  if (Exit.isSuccess(exit)) {
    process.stdout.write(`${JSON.stringify(exit.value)}\n`);
    return;
  }
  const error = Cause.squash(exit.cause);
  const message = error instanceof Error ? error.message : String(error);
  process.stderr.write(`adapter refused to build: ${message}\n`);
  process.exit(1);
}

main();
