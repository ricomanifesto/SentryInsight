import fs from "node:fs";
import path from "node:path";

import {
  assertRelativePath,
  canonicalJson,
  inventoryDigest,
  inventoryOfDir,
  sha256,
} from "./canonical";
import { InventoryError } from "./errors";
import type { GitClient } from "./git";
import { LAYOUT } from "./release";

const ADAPTER_SOURCE = path.join(__dirname, "..", "adapter", "build.js");
export const PROVIDER_CONFIG = Object.freeze({
  buildCommand: `node ${LAYOUT.adapter}`,
  framework: null,
});

export const DEFAULT_ALLOWED_DOT_FILES: ReadonlySet<string> = new Set([
  ".nojekyll",
]);

const PRIVATE_SEGMENT_NAMES: ReadonlySet<string> = new Set([
  "__pycache__",
  "agent-instructions.md",
  "agent.md",
  "agent_instructions.md",
  "agents.md",
  "assistant-instructions.md",
  "assistant_instructions.md",
  "claude.md",
  "copilot-instructions.md",
  "gemini.md",
  "node_modules",
  "playwright-report",
  "test-results",
  "thumbs.db",
  "venv",
]);

const IMPLEMENTATION_FILE_PATTERN =
  /(\.(py|go|sh|ya?ml|toml|lock|map)|^package(-lock)?\.json)$/i;
const PRIVATE_EVIDENCE_PATTERN = /(receipt|screenshot|\.log$)/i;

export function assertPublicArtifactPath(
  relativePath: string,
  options?: { readonly allowedDotFiles?: ReadonlySet<string> },
): void {
  assertRelativePath(relativePath);
  const allowedDotFiles = options?.allowedDotFiles ?? DEFAULT_ALLOWED_DOT_FILES;
  const segments = relativePath.split("/");
  for (const segment of segments) {
    if (segment.startsWith(".") && !allowedDotFiles.has(relativePath)) {
      throw new InventoryError({
        message: `${relativePath} is a dot path and must not be published`,
      });
    }
    if (PRIVATE_SEGMENT_NAMES.has(segment.toLowerCase())) {
      throw new InventoryError({
        message: `${relativePath} is a private or implementation path and must not be published`,
      });
    }
  }
  if (relativePath.toLowerCase().startsWith("docs/notes/")) {
    throw new InventoryError({
      message: `${relativePath} is a private or implementation path and must not be published`,
    });
  }
  const name = segments[segments.length - 1];
  if (IMPLEMENTATION_FILE_PATTERN.test(name)) {
    throw new InventoryError({
      message: `${relativePath} is an implementation file and must not be published`,
    });
  }
  if (PRIVATE_EVIDENCE_PATTERN.test(name)) {
    throw new InventoryError({
      message: `${relativePath} looks like private evidence (receipt, log or screenshot)`,
    });
  }
}

export function treeDigestOf(files: Map<string, Buffer>): string {
  return inventoryDigest(
    [...files].map(([relativePath, bytes]) => ({
      path: relativePath,
      sha256: sha256(bytes),
    })),
  );
}

export function buildArtifactTree(params: {
  readonly payloadDir: string;
  readonly descriptorBytes: Buffer | Uint8Array;
}): { readonly files: Map<string, Buffer>; readonly treeDigest: string } {
  const { payloadDir, descriptorBytes } = params;
  const files = new Map<string, Buffer>();
  for (const entry of inventoryOfDir(payloadDir)) {
    assertPublicArtifactPath(entry.path);
    files.set(
      `${LAYOUT.payloadPrefix}${entry.path}`,
      fs.readFileSync(path.join(payloadDir, ...entry.path.split("/"))),
    );
  }
  files.set(LAYOUT.descriptor, Buffer.from(descriptorBytes));
  files.set(LAYOUT.adapter, fs.readFileSync(ADAPTER_SOURCE));
  files.set(LAYOUT.providerConfig, Buffer.from(canonicalJson(PROVIDER_CONFIG)));
  return { files, treeDigest: treeDigestOf(files) };
}

function lstatIfExists(targetPath: string): fs.Stats | null {
  try {
    return fs.lstatSync(targetPath);
  } catch (error) {
    if ((error as NodeJS.ErrnoException)?.code === "ENOENT") return null;
    throw error;
  }
}

// Validate the entire tree inventory (safe relative paths, regular blob modes,
// no pre-existing files or symlinks along target segments) BEFORE reading any
// blobs from Git or writing anything to disk.
export function extractPayload(
  git: Pick<GitClient, "listTree" | "readBlobs">,
  commit: string,
  targetDir: string,
): string {
  const rootStats = lstatIfExists(targetDir);
  if (rootStats) {
    if (rootStats.isSymbolicLink()) {
      throw new Error(`target directory ${targetDir} is a symlink`);
    }
    if (!rootStats.isDirectory()) {
      throw new Error(`target directory ${targetDir} is not a directory`);
    }
  }

  const entries = git
    .listTree(commit)
    .filter((entry) => entry.path.startsWith(LAYOUT.payloadPrefix));

  const seenFiles = new Set<string>();
  const seenDirs = new Set<string>();
  const planned: Array<{
    readonly oid: string;
    readonly relativePath: string;
    readonly target: string;
  }> = [];

  for (const entry of entries) {
    if (
      (entry.mode !== "100644" && entry.mode !== "100755") ||
      (entry.type !== undefined && entry.type !== "blob")
    ) {
      throw new Error(`${entry.path} is not a regular file in ${commit}`);
    }
    const relativePath = entry.path.slice(LAYOUT.payloadPrefix.length);
    assertPublicArtifactPath(relativePath);
    if (seenFiles.has(relativePath) || seenDirs.has(relativePath)) {
      throw new Error(`${relativePath} collides with another payload path`);
    }

    const segments = relativePath.split("/");
    let current = targetDir;
    for (let index = 0; index < segments.length; index += 1) {
      current = path.join(current, segments[index]);
      const prefix = segments.slice(0, index + 1).join("/");
      const isLast = index === segments.length - 1;
      const stats = lstatIfExists(current);
      if (isLast) {
        if (stats) {
          if (stats.isSymbolicLink()) {
            throw new Error(
              `${relativePath} refuses pre-existing symlink in target directory`,
            );
          }
          throw new Error(
            `${relativePath} already exists in target directory`,
          );
        }
        seenFiles.add(relativePath);
      } else {
        if (seenFiles.has(prefix)) {
          throw new Error(`${relativePath} collides with another payload path`);
        }
        seenDirs.add(prefix);
        if (stats) {
          if (stats.isSymbolicLink()) {
            throw new Error(
              `${relativePath} traverses a symlink in target directory`,
            );
          }
          if (!stats.isDirectory()) {
            throw new Error(
              `${relativePath} collides with an existing file in target directory`,
            );
          }
        }
      }
    }

    planned.push({
      oid: entry.oid,
      relativePath,
      target: current,
    });
  }

  const blobs = git.readBlobs(planned.map((item) => item.oid));
  planned.forEach((item, index) => {
    fs.mkdirSync(path.dirname(item.target), { recursive: true });
    fs.writeFileSync(item.target, blobs[index]);
  });
  return targetDir;
}
