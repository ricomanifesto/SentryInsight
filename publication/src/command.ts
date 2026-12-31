import childProcess from "node:child_process";

// A command that never started, or that was cut off before it finished. It gave
// no answer, so callers must not read it as "absent", "no" or "refused".
export class CommandStopped extends Error {
  readonly _tag = "CommandStopped" as const;

  constructor(
    message: string,
    readonly started: boolean,
  ) {
    super(message);
    this.name = "CommandStopped";
  }
}

export interface CommandOptions {
  // Used in errors in place of the arguments, which can be long.
  readonly name: string;
  readonly timeoutMs: number;
  readonly cwd: string;
  readonly env: NodeJS.ProcessEnv;
  readonly input?: string | Buffer;
  readonly maxBuffer?: number;
}

export interface CommandResult {
  readonly status: number;
  readonly stdout: Buffer;
  readonly stderr: Buffer;
}

// The program leads its own process group, so the helpers it started can be
// ended with it. Git leaves its network helper running when only Git is killed.
// spawnSync honours this option although its types leave it out.
const OWN_GROUP = { detached: true };

function endGroup(leader: number): void {
  try {
    process.kill(-leader, "SIGKILL");
  } catch {
    // The whole group has already ended.
  }
}

export function runCommand(
  program: string,
  args: ReadonlyArray<string>,
  options: CommandOptions,
): CommandResult {
  const { name, timeoutMs, cwd, env, input, maxBuffer } = options;
  const result = childProcess.spawnSync(program, args, {
    ...OWN_GROUP,
    cwd,
    env,
    input,
    maxBuffer,
    timeout: timeoutMs,
    killSignal: "SIGKILL",
  });
  const code = (result.error as NodeJS.ErrnoException | undefined)?.code;
  // A process id of zero means that nothing started.
  if (!result.pid) {
    throw new CommandStopped(`${name} could not start: ${code}`, false);
  }
  if (result.error || result.status === null) endGroup(result.pid);
  // A program can end while a helper still holds its output open. The output
  // may then be incomplete, so its exit status is no answer. A program that
  // stops reading its input has still answered.
  if (result.status !== null && (!result.error || code === "EPIPE")) {
    return { status: result.status, stdout: result.stdout, stderr: result.stderr };
  }
  throw new CommandStopped(
    code === "ETIMEDOUT"
      ? `${name} did not finish within ${timeoutMs / 1000} seconds`
      : `${name} was stopped: ${code ?? result.signal}`,
    true,
  );
}
