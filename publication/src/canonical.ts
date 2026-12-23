import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { Effect, Schema } from "effect";

import { InventoryError } from "./errors";
import { runEffectSync } from "./runtime";

export const SHA1_PATTERN = /^[0-9a-f]{40}$/;
export const SHA256_PATTERN = /^[0-9a-f]{64}$/;
const INVENTORY_LINE = /^([0-9a-f]{64}) {2}([^\n]+)$/;

export const Sha1HexSchema = Schema.String.check(Schema.isPattern(SHA1_PATTERN));
export const Sha256HexSchema = Schema.String.check(Schema.isPattern(SHA256_PATTERN));

export function isSafeRelativePath(relativePath: string): boolean {
  if (!relativePath || relativePath.startsWith("/") || relativePath.includes("\\") || /[\0\r\n]/.test(relativePath)) {
    return false;
  }
  const segments = relativePath.split("/");
  return !segments.some((segment) => segment === "" || segment === "." || segment === "..");
}

export const SafeRelativePathSchema = Schema.String.check(
  Schema.makeFilter((value) =>
    isSafeRelativePath(value)
      ? true
      : `${JSON.stringify(value)} is not a safe relative path`,
  ),
);

export const InventoryEntrySchema = Schema.Struct({
  path: SafeRelativePathSchema,
  sha256: Sha256HexSchema,
});

export const InventoryFileEntrySchema = Schema.Struct({
  path: SafeRelativePathSchema,
  sha256: Sha256HexSchema,
  bytes: Schema.Int.check(Schema.isGreaterThanOrEqualTo(0)),
});

export type InventoryEntry = typeof InventoryEntrySchema["Type"];
export type InventoryFileEntry = typeof InventoryFileEntrySchema["Type"];

export function sha256(bytes: string | Uint8Array): string {
  return crypto.createHash("sha256").update(bytes).digest("hex");
}

export function comparePaths(left: string, right: string): number {
  return Buffer.compare(Buffer.from(left), Buffer.from(right));
}

export const assertRelativePathEffect = Effect.fnUntraced(function*(
  relativePath: unknown,
): Effect.fn.Return<string, InventoryError> {
  if (typeof relativePath !== "string" || !isSafeRelativePath(relativePath)) {
    return yield* new InventoryError({
      message: `${JSON.stringify(relativePath)} is not a safe relative path`,
    });
  }
  return relativePath;
});

export function assertRelativePath(relativePath: string): void {
  runEffectSync(assertRelativePathEffect(relativePath));
}

export const inventoryOfDirEffect = Effect.fnUntraced(function*(
  root: string,
): Effect.fn.Return<Array<InventoryFileEntry>, InventoryError> {
  const entries: Array<InventoryFileEntry> = [];
  const visit = (directory: string, prefix: string): Effect.Effect<void, InventoryError> =>
    Effect.gen(function*() {
      const names = fs.readdirSync(directory);
      for (const name of names) {
        const absolute = path.join(directory, name);
        const relative = prefix ? `${prefix}/${name}` : name;
        const stats = fs.lstatSync(absolute);
        if (stats.isSymbolicLink()) {
          return yield* new InventoryError({
            message: `${relative} is a symlink; symlinks are refused`,
          });
        }
        if (stats.isDirectory()) {
          yield* visit(absolute, relative);
        } else if (stats.isFile()) {
          const bytes = fs.readFileSync(absolute);
          entries.push({ path: relative, sha256: sha256(bytes), bytes: bytes.length });
        } else {
          return yield* new InventoryError({
            message: `${relative} is not a regular file`,
          });
        }
      }
    });
  yield* visit(root, "");
  return entries.sort((left, right) => comparePaths(left.path, right.path));
});

export function inventoryOfDir(root: string): Array<InventoryFileEntry> {
  return runEffectSync(inventoryOfDirEffect(root));
}

export const inventoryTextEffect = Effect.fnUntraced(function*(
  entries: ReadonlyArray<InventoryEntry>,
): Effect.fn.Return<string, InventoryError> {
  const sorted = [...entries].sort((left, right) => comparePaths(left.path, right.path));
  for (let index = 0; index < sorted.length; index += 1) {
    yield* assertRelativePathEffect(sorted[index].path);
    if (index > 0 && sorted[index - 1].path === sorted[index].path) {
      return yield* new InventoryError({
        message: `${sorted[index].path} is listed twice`,
      });
    }
  }
  return sorted.map((entry) => `${entry.sha256}  ${entry.path}\n`).join("");
});

export function inventoryText(entries: ReadonlyArray<InventoryEntry>): string {
  return runEffectSync(inventoryTextEffect(entries));
}

export function inventoryDigest(entries: ReadonlyArray<InventoryEntry>): string {
  return sha256(inventoryText(entries));
}

export const parseInventoryEffect = Effect.fnUntraced(function*(
  text: string | Buffer,
): Effect.fn.Return<Array<InventoryEntry>, InventoryError> {
  const source = Buffer.isBuffer(text) ? text.toString("utf8") : text;
  if (source && !source.endsWith("\n")) {
    return yield* new InventoryError({
      message: "inventory is malformed: missing final newline",
    });
  }
  const lines = source.split("\n").slice(0, -1);
  const entries: Array<InventoryEntry> = [];
  for (let index = 0; index < lines.length; index += 1) {
    const match = lines[index].match(INVENTORY_LINE);
    if (!match) {
      return yield* new InventoryError({
        message: `inventory is malformed at line ${index + 1}`,
      });
    }
    const safePath = yield* assertRelativePathEffect(match[2]);
    entries.push({ path: safePath, sha256: match[1] });
  }
  for (let index = 1; index < entries.length; index += 1) {
    if (comparePaths(entries[index - 1].path, entries[index].path) >= 0) {
      return yield* new InventoryError({
        message: "inventory is not sorted bytewise or repeats a path",
      });
    }
  }
  return entries;
});

export function parseInventory(text: string | Buffer): Array<InventoryEntry> {
  return runEffectSync(parseInventoryEffect(text));
}

function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys);
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    return Object.fromEntries(
      Object.keys(record)
        .sort()
        .filter((key) => record[key] !== undefined)
        .map((key) => [key, sortKeys(record[key])]),
    );
  }
  return value;
}

export function canonicalJson(value: unknown): string {
  return `${JSON.stringify(sortKeys(value), null, 2)}\n`;
}
