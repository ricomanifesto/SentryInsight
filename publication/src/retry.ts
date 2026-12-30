import { Clock, Duration, Effect, Schedule } from "effect";

export type ResponseHeaders =
  | { get(name: string): string | null | undefined }
  | Record<string, string | undefined>;

export interface TimeLimit {
  readonly limitMs: number;
  readonly remainingMs: () => number;
}

// Counted on the monotonic clock, so a wall-clock change cannot move the limit.
export const startTimeLimit = (limitMs: number): Effect.Effect<TimeLimit> =>
  Effect.map(Clock.Clock, (clock) => {
    const startedAt = clock.monotonicTimeNanosUnsafe();
    return {
      limitMs,
      remainingMs: () =>
        limitMs - Number(clock.monotonicTimeNanosUnsafe() - startedAt) / 1e6,
    };
  });

// The time a request may take. Refuses to start one when none is left.
export function requestTimeoutMs(limit: TimeLimit): number {
  const remaining = Math.ceil(limit.remainingMs());
  if (remaining <= 0) throw new Error("no time left for another request");
  return remaining;
}

// The standard HTTP date and the two older forms that recipients must accept.
const HTTP_DATE =
  /^(?:[A-Z][a-z]{2}, \d\d [A-Z][a-z]{2} \d{4} \d\d:\d\d:\d\d GMT|[A-Z][a-z]+day, \d\d-[A-Z][a-z]{2}-\d\d \d\d:\d\d:\d\d GMT|[A-Z][a-z]{2} [A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d \d{4})$/;

export function headerOf(
  headers: ResponseHeaders | undefined,
  name: string,
): string | undefined {
  if (!headers) return undefined;
  if ("get" in headers && typeof headers.get === "function") {
    return headers.get(name) ?? undefined;
  }
  return (headers as Record<string, string | undefined>)[name];
}

// The wait an error response asks for. An unreadable value asks for none.
export function requestedWaitMs(
  response: { readonly status: number; readonly headers?: ResponseHeaders },
  nowMs: number,
): number {
  if (response.status < 400) return 0;
  const text = headerOf(response.headers, "retry-after")?.trim() ?? "";
  if (/^\d+$/.test(text)) {
    return Math.min(Number(text) * 1000, Number.MAX_SAFE_INTEGER);
  }
  if (!HTTP_DATE.test(text)) return 0;
  const dateMs = Date.parse(text.endsWith("GMT") ? text : `${text} GMT`);
  return dateMs > nowMs ? dateMs - nowMs : 0;
}

// Waits for the usual backoff, or longer when the server asks for it, and
// gives up when that wait would leave no time for another attempt.
export const retryWithin = (
  limit: TimeLimit,
  options: {
    readonly retries: number;
    readonly backoffMs: (attempt: number) => number;
  },
) =>
  Schedule.recurs(options.retries).pipe(
    Schedule.setInputType<{ readonly retryAfterMs: number }>(),
    Schedule.addDelay(({ attempt, input }) =>
      Effect.succeed(
        Duration.millis(
          Math.max(options.backoffMs(attempt), input.retryAfterMs),
        ),
      ),
    ),
    Schedule.while(
      ({ duration }) => Duration.toMillis(duration) < limit.remainingMs(),
    ),
  );
