import fs from "node:fs";
import path from "node:path";
import { Effect } from "effect";

import { assertRelativePath } from "./canonical";
import { CommandStopped, runCommand } from "./command";
import { CompareAndSetLost, errorMessage } from "./errors";
import { runEffectSync, withTempDir } from "./runtime";

export { CompareAndSetLost };

// Network commands usually take about a second. The slowest full clone in the
// publishing jobs took 24.
export const GIT_COMMAND_LIMIT_MS = 45_000;
// All Git commands of one client together. Two live checks, the sends and this
// have to fit the publishing job.
export const GIT_TOTAL_LIMIT_MS = 150_000;

export interface GitRunOptions {
  readonly input?: string | Buffer;
  readonly encoding?: "utf8" | "buffer";
  readonly extraEnv?: NodeJS.ProcessEnv;
  readonly allowFailure?: boolean;
}

export interface GitTreeEntry {
  readonly mode: string;
  readonly type: string;
  readonly oid: string;
  readonly path: string;
}

export interface CommitFilesOptions {
  readonly parent?: string | null;
  readonly inheritFromCommit?: string | null;
  readonly message: string;
  readonly extraEnv?: NodeJS.ProcessEnv;
}

export interface GitClient {
  run(args: ReadonlyArray<string>, options?: { input?: string | Buffer; encoding?: "utf8"; extraEnv?: NodeJS.ProcessEnv; allowFailure?: false }): string;
  run(args: ReadonlyArray<string>, options: { input?: string | Buffer; encoding: "buffer"; extraEnv?: NodeJS.ProcessEnv; allowFailure?: false }): Buffer;
  run(args: ReadonlyArray<string>, options: { input?: string | Buffer; encoding?: "utf8"; extraEnv?: NodeJS.ProcessEnv; allowFailure: true }): string | null;
  run(args: ReadonlyArray<string>, options: { input?: string | Buffer; encoding: "buffer"; extraEnv?: NodeJS.ProcessEnv; allowFailure: true }): Buffer | null;
  run(args: ReadonlyArray<string>, options?: GitRunOptions): string | Buffer | null;
  fetchBranch(remote: string, branch: string): string | null;
  showFile(commit: string, filePath: string, options?: { encoding?: "buffer" }): Buffer | null;
  showFile(commit: string, filePath: string, options: { encoding: "utf8" }): string | null;
  listTree(commit: string): Array<GitTreeEntry>;
  isAncestor(ancestor: string, descendant: string): boolean;
  commitDate(revision: string): string;
  commitFiles(files: Map<string, Buffer | Uint8Array | string> | Iterable<[string, Buffer | Uint8Array | string]>, options: CommitFilesOptions): string;
  // Returns the tip, which is a later commit when another writer built on this one.
  pushBranch(remote: string, commit: string, branch: string, expected: string | null): string;
  readBlobs(oids: ReadonlyArray<string>): Array<Buffer>;
  timeLeftMs(): number;
}

export function createGit(
  repoRoot: string,
  options: {
    readonly env?: NodeJS.ProcessEnv;
    readonly commandLimitMs?: number;
    readonly totalLimitMs?: number;
  } = {},
): GitClient {
  const env = options.env ?? process.env;
  const commandLimitMs = options.commandLimitMs ?? GIT_COMMAND_LIMIT_MS;
  const totalLimitMs = options.totalLimitMs ?? GIT_TOTAL_LIMIT_MS;
  let spentMs = 0;
  const timeLeftMs = () => totalLimitMs - spentMs;

  function runLimited(
    args: ReadonlyArray<string>,
    opts: Pick<GitRunOptions, "input" | "extraEnv">,
  ) {
    const name = `git ${args[0]}`;
    const timeoutMs = Math.ceil(Math.min(commandLimitMs, timeLeftMs()));
    if (timeoutMs <= 0) {
      throw new CommandStopped(
        `${name} was not started: this run has used its ${totalLimitMs / 1000} seconds for Git`,
        false,
      );
    }
    const startedAt = performance.now();
    try {
      return runCommand("git", args, {
        name,
        timeoutMs,
        cwd: repoRoot,
        env: { ...env, ...opts.extraEnv },
        input: opts.input,
        maxBuffer: 512 * 1024 * 1024,
      });
    } finally {
      spentMs += performance.now() - startedAt;
    }
  }

  function run(
    args: ReadonlyArray<string>,
    opts: GitRunOptions = {},
  ): string | Buffer | null {
    const { encoding = "utf8", allowFailure = false } = opts;
    const result = runLimited(args, opts);
    if (result.status !== 0) {
      if (allowFailure) return null;
      const stderr = result.stderr.toString("utf8");
      const error = new Error(
        `git ${args.join(" ")} failed: ${stderr.trim()}`,
      ) as Error & { stderr?: string };
      error.stderr = stderr;
      throw error;
    }
    return encoding === "buffer"
      ? result.stdout
      : result.stdout.toString("utf8").trim();
  }

  const git: GitClient = {
    run: run as GitClient["run"],
    fetchBranch(remote, branch) {
      const listed = run(["ls-remote", remote, `refs/heads/${branch}`]) as string;
      if (!listed) return null;
      run([
        "fetch",
        "--quiet",
        "--no-tags",
        remote,
        `+refs/heads/${branch}:refs/publication/remote/${branch}`,
      ]);
      return run(["rev-parse", "--verify", `refs/publication/remote/${branch}^{commit}`]) as string;
    },
    showFile(commit, filePath, opts = {}) {
      const encoding = opts.encoding ?? "buffer";
      return run(["show", `${commit}:${filePath}`], {
        encoding,
        allowFailure: true,
      }) as never;
    },
    listTree(commit) {
      const output = run([
        "ls-tree",
        "-r",
        "-z",
        "--full-tree",
        commit,
      ]) as string;
      return output
        .split("\0")
        .filter(Boolean)
        .map((line) => {
          const tab = line.indexOf("\t");
          const [mode, type, oid] = line.slice(0, tab).split(" ");
          return { mode, type, oid, path: line.slice(tab + 1) };
        });
    },
    isAncestor(ancestor, descendant) {
      return (
        run(["merge-base", "--is-ancestor", ancestor, descendant], {
          allowFailure: true,
        }) !== null
      );
    },
    commitDate(revision) {
      return run(["show", "-s", "--format=%cI", revision]) as string;
    },
    commitFiles(files, { parent, inheritFromCommit, message, extraEnv = {} }) {
      const entries = [...files];
      // Validate every relative path BEFORE creating any temporary directory or invoking git.
      for (const [relativePath] of entries) {
        assertRelativePath(relativePath);
      }
      return runEffectSync(
        withTempDir("publication-tree-", (scratch) =>
          Effect.sync(() => {
            const index = path.join(scratch, "index");
            const tree = path.join(scratch, "tree");
            for (const [relativePath, bytes] of entries) {
              const target = path.join(tree, ...relativePath.split("/"));
              fs.mkdirSync(path.dirname(target), { recursive: true });
              fs.writeFileSync(target, bytes);
            }
            fs.mkdirSync(tree, { recursive: true });
            const scoped = {
              GIT_INDEX_FILE: index,
              GIT_WORK_TREE: tree,
              ...extraEnv,
            };
            if (inheritFromCommit) {
              run(["read-tree", inheritFromCommit], { extraEnv: scoped });
              if (entries.length > 0) {
                run(
                  [
                    "--literal-pathspecs",
                    "--work-tree",
                    tree,
                    "add",
                    "--force",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                  ],
                  {
                    extraEnv: scoped,
                    input: Buffer.from(
                      entries.map(([relativePath]) => relativePath).join("\0"),
                    ),
                  },
                );
              }
            } else {
              run(["--work-tree", tree, "add", "--all", "--force", "."], {
                extraEnv: scoped,
              });
            }
            const treeId = run(["write-tree"], { extraEnv: scoped }) as string;
            const args = ["commit-tree", treeId, "-m", message];
            if (parent) args.push("-p", parent);
            return run(args, { extraEnv }) as string;
          }),
        ),
      );
    },
    pushBranch(remote, commit, branch, expected) {
      const lease = `--force-with-lease=refs/heads/${branch}:${expected || ""}`;
      let stopped: CommandStopped | null = null;
      try {
        const pushed = run(
          [
            "push",
            "--quiet",
            "--porcelain",
            lease,
            remote,
            `${commit}:refs/heads/${branch}`,
          ],
          { allowFailure: true },
        );
        if (pushed !== null) return commit;
      } catch (error) {
        if (!(error instanceof CommandStopped) || !error.started) throw error;
        stopped = error;
      }
      // A failed push may still have landed, and another writer may already have
      // built on it. Taking that for a lost race would record it twice.
      let current: string | null;
      try {
        current = git.fetchBranch(remote, branch);
        if (current !== null && git.isAncestor(commit, current)) return current;
      } catch (error) {
        throw new Error(
          `push of ${branch} to ${remote} failed and its outcome is unknown: ${errorMessage(error)}`,
        );
      }
      if (current !== (expected || null)) {
        throw new CompareAndSetLost(
          `${branch} moved on the remote (expected ${expected || "absent"}, found ${current || "absent"})`,
        );
      }
      throw new Error(
        `push of ${branch} to ${remote} failed${stopped ? `: ${stopped.message}, and it had not landed` : ""}`,
      );
    },
    readBlobs(oids) {
      if (oids.length === 0) return [];
      const output = run(["cat-file", "--batch"], {
        input: `${oids.join("\n")}\n`,
        encoding: "buffer",
      }) as Buffer;
      const blobs: Array<Buffer> = [];
      let offset = 0;
      for (const oid of oids) {
        const newline = output.indexOf(10, offset);
        const [headerOid, type, size] = output
          .subarray(offset, newline)
          .toString("utf8")
          .split(" ");
        if (headerOid !== oid || type !== "blob") {
          throw new Error(`git object ${oid} is not a readable blob`);
        }
        blobs.push(output.subarray(newline + 1, newline + 1 + Number(size)));
        offset = newline + 1 + Number(size) + 1;
      }
      return blobs;
    },
    timeLeftMs,
  };
  return git;
}
