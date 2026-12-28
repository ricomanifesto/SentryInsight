import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Cause, Clock, Duration, Effect, Exit, Scope } from "effect";

export { Clock, Effect };

export type NowFn = () => Date;
export type SleepFn = (ms: number) => Promise<void> | void;
export type MonotonicNowFn = () => number;

export const defaultNow: NowFn = () => new Date();
export const defaultSleep: SleepFn = (ms) =>
  new Promise((resolve) => setTimeout(resolve, ms));

const defaultMonotonicNanos = (): bigint => {
  if (typeof performance !== "undefined" && typeof performance.now === "function") {
    return BigInt(Math.round(performance.now() * 1_000_000));
  }
  return process.hrtime.bigint();
};

export function makeClock(options: {
  readonly now?: NowFn;
  readonly sleep?: SleepFn;
  readonly monotonic?: MonotonicNowFn;
}): Clock.Clock {
  const now = options.now ?? defaultNow;
  const sleep = options.sleep ?? defaultSleep;
  const readMillis = () => now().getTime();
  const readWallNanos = () => {
    const ms = readMillis();
    return Number.isFinite(ms) ? BigInt(Math.trunc(ms)) * 1_000_000n : 0n;
  };
  const readMonotonicNanos = options.monotonic
    ? () => {
        const ms = options.monotonic!();
        return Number.isFinite(ms) ? BigInt(Math.round(ms * 1_000_000)) : 0n;
      }
    : !options.now || options.now === defaultNow
      ? defaultMonotonicNanos
      : readWallNanos;
  return {
    currentTimeMillisUnsafe: readMillis,
    currentTimeMillis: Effect.sync(readMillis),
    currentTimeNanosUnsafe: readWallNanos,
    currentTimeNanos: Effect.sync(readWallNanos),
    monotonicTimeNanosUnsafe: readMonotonicNanos,
    monotonicTimeNanos: Effect.sync(readMonotonicNanos),
    sleep: (duration) =>
      Effect.promise(() => Promise.resolve(sleep(Duration.toMillis(duration)))),
  };
}

export function withClock<A, E, R>(
  effect: Effect.Effect<A, E, R>,
  options: {
    readonly now?: NowFn;
    readonly sleep?: SleepFn;
    readonly monotonic?: MonotonicNowFn;
  },
): Effect.Effect<A, E, R> {
  const isDefaultNow = !options.now || options.now === defaultNow;
  const isDefaultSleep = !options.sleep || options.sleep === defaultSleep;
  if (isDefaultNow && isDefaultSleep && !options.monotonic) return effect;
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
