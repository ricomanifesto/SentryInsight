import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Cause, Clock, Duration, Effect, Exit, Scope } from "effect";

export type NowFn = () => Date;
export type SleepFn = (ms: number) => Promise<void> | void;

export const defaultNow: NowFn = () => new Date();
export const defaultSleep: SleepFn = (ms) =>
  new Promise((resolve) => setTimeout(resolve, ms));

export function makeClock(options: {
  readonly now?: NowFn;
  readonly sleep?: SleepFn;
}): Clock.Clock {
  const now = options.now ?? defaultNow;
  const sleep = options.sleep ?? defaultSleep;
  const readMillis = () => now().getTime();
  const readNanos = () => {
    const ms = readMillis();
    return Number.isFinite(ms) ? BigInt(Math.trunc(ms)) * 1_000_000n : 0n;
  };
  return {
    currentTimeMillisUnsafe: readMillis,
    currentTimeMillis: Effect.sync(readMillis),
    currentTimeNanosUnsafe: readNanos,
    currentTimeNanos: Effect.sync(readNanos),
    monotonicTimeNanosUnsafe: readNanos,
    monotonicTimeNanos: Effect.sync(readNanos),
    sleep: (duration) =>
      Effect.promise(() => Promise.resolve(sleep(Duration.toMillis(duration)))),
  };
}

export function withClock<A, E, R>(
  effect: Effect.Effect<A, E, R>,
  options: { readonly now?: NowFn; readonly sleep?: SleepFn },
): Effect.Effect<A, E, R> {
  if (!options.now && !options.sleep) return effect;
  return Effect.provideService(effect, Clock.Clock, makeClock(options));
}

export const acquireTempDir = (prefix: string): Effect.Effect<string, never, Scope.Scope> =>
  Effect.acquireRelease(
    Effect.sync(() => fs.mkdtempSync(path.join(os.tmpdir(), prefix))),
    (dir) =>
      Effect.sync(() => {
        fs.rmSync(dir, { recursive: true, force: true });
      }),
  );

export const withTempDir = <A, E, R>(
  prefix: string,
  use: (dir: string) => Effect.Effect<A, E, R>,
): Effect.Effect<A, E, Exclude<R, Scope.Scope>> =>
  Effect.scoped(
    Effect.gen(function*() {
      const dir = yield* acquireTempDir(prefix);
      return yield* use(dir);
    }),
  );

export function runEffectSync<A, E>(effect: Effect.Effect<A, E>): A {
  const exit = Effect.runSyncExit(effect);
  if (Exit.isSuccess(exit)) return exit.value;
  throw Cause.squash(exit.cause);
}

export async function runEffectPromise<A, E>(
  effect: Effect.Effect<A, E>,
): Promise<A> {
  const exit = await Effect.runPromiseExit(effect);
  if (Exit.isSuccess(exit)) return exit.value;
  throw Cause.squash(exit.cause);
}
