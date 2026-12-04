import { Effect, Schema } from "effect";

import { canonicalJson, sha256 } from "./canonical";
import { BudgetError } from "./errors";
import {
  AdmissionKeySchema,
  RevisionHexSchema,
  RunIdSchema,
  Sha256LowerSchema,
} from "./request-budget";
import { NowFn, defaultNow, runEffectSync } from "./runtime";
import type { StateRecord, Store } from "./store";

export const PROFILE = Object.freeze({
  id: "kimi-moonshot-verification-20261117",
  model: "moonshotai/kimi-k3.1-pro",
  provider: "moonshotai/mxfp4",
  reportAttempts: 3,
  reportContext: 1048576,
  reportOutput: 32000,
  reportPromptPrice: "2",
  reportCompletionPrice: "10",
  triageModel: "typesafe/jev-1.13",
  triageProvider: "typesafe",
  triageRequests: 64,
  triageContext: 262144,
  triagePromptPrice: "0.042",
  triageCompletionPrice: "0",
  reserveMicrousd: Math.ceil(
    3 * (1048576 * 2 + 32000 * 10) + (64 * 262144 * 42) / 1000,
  ),
  limitMicrousd: 8000000,
  periodMicrousd: 20000000,
  periodStart: "2026-11-01T00:00:00.000Z",
  periodEnd: "2026-12-01T00:00:00.000Z",
});

export const PROFILE_SHA256 = sha256(canonicalJson(PROFILE));

const NonNegSafeIntSchema = Schema.Number.check(
  Schema.makeFilter((value) => Number.isSafeInteger(value) && value >= 0),
);

export const VerificationIdentitySchema = Schema.Struct({
  admissionKey: AdmissionKeySchema,
  runId: RunIdSchema,
  revision: RevisionHexSchema,
  runAttempt: Schema.Literal("1"),
});

export const BillingEvidenceSchema = Schema.Struct({
  billing: Schema.Literal("credits-no-applicable-byok"),
  coverage: Schema.Literal("all-applicable-ci-keys"),
  periodStart: Schema.Literal(PROFILE.periodStart),
  periodEnd: Schema.Literal(PROFILE.periodEnd),
  actualMicrousd: NonNegSafeIntSchema,
  scopeSha256: Sha256LowerSchema,
  checkedAt: Schema.String,
});

export const TriageClaimSchema = Schema.Struct({
  slot: Schema.Int.check(
    Schema.isBetween({ minimum: 0, maximum: PROFILE.triageRequests - 1 }),
  ),
  requestSha256: Sha256LowerSchema,
});

export type BillingEvidence = typeof BillingEvidenceSchema["Type"];

const decodeVerificationIdentity = Schema.decodeUnknownEffect(
  VerificationIdentitySchema,
);
const isBillingEvidence = Schema.is(BillingEvidenceSchema);
const isTriageClaim = Schema.is(TriageClaimSchema);

const money = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0;

const same = (left: StateRecord, right: Record<string, unknown>): boolean =>
  Object.keys(right).every((key) => left[key] === right[key]);

export interface VerificationIdentityOptions {
  readonly admissionKey: string;
  readonly runId: string;
  readonly revision: string;
  readonly runAttempt: string;
}

export interface BoundVerificationIdentity {
  readonly admission_key: string;
  readonly run_id: string;
  readonly revision: string;
  readonly profile_id: string;
  readonly profile_sha256: string;
}

function identity(options: VerificationIdentityOptions): BoundVerificationIdentity {
  const parsed = runEffectSync(
    decodeVerificationIdentity({
      admissionKey: options.admissionKey,
      runId: options.runId,
      revision: options.revision,
      runAttempt: options.runAttempt,
    }).pipe(
      Effect.mapError(
        () => new BudgetError({ message: "invalid verification identity" }),
      ),
    ),
  );
  return {
    admission_key: parsed.admissionKey,
    run_id: parsed.runId,
    revision: parsed.revision,
    profile_id: PROFILE.id,
    profile_sha256: PROFILE_SHA256,
  };
}

function billingEvidence(
  value: unknown,
  nowMs: number,
): BillingEvidence & Record<string, unknown> {
  // This is an explicit, fresh operator attestation from the existing
  // management view, not a claim inferred from ordinary key metadata or
  // response usage.cost. No credentials or account details are persisted.
  if (
    !Number.isFinite(nowMs) ||
    !isBillingEvidence(value) ||
    !Number.isFinite(Date.parse(value.checkedAt)) ||
    nowMs - Date.parse(value.checkedAt) < 0 ||
    nowMs - Date.parse(value.checkedAt) >= 3600000 ||
    nowMs < Date.parse(PROFILE.periodStart) ||
    nowMs >= Date.parse(PROFILE.periodEnd)
  ) {
    throw new BudgetError({
      message: "verification billing evidence unavailable",
    });
  }
  return value as BillingEvidence & Record<string, unknown>;
}

function historicalLiability(records: ReadonlyArray<StateRecord>): {
  readonly uncertain: number;
  readonly settled: number;
} {
  const opening = records.filter((row) => row.stage === "pilot_opening");
  if (
    opening.length !== 1 ||
    opening[0].periodStart !== PROFILE.periodStart ||
    opening[0].periodEnd !== PROFILE.periodEnd ||
    opening[0].amountMicrousd !== 0
  ) {
    throw new BudgetError({ message: "historical period evidence unavailable" });
  }
  const held = new Map<string, number>();
  let settled = 0;
  for (const row of records) {
    if (row.stage === "spend_reserved") {
      if (
        typeof row.generationToken !== "string" ||
        held.has(row.generationToken) ||
        !money(row.amountMicrousd)
      ) {
        throw new BudgetError({ message: "invalid historical reservation" });
      }
      held.set(row.generationToken, row.amountMicrousd);
    } else if (row.stage === "spend_settled") {
      const token = row.generationToken;
      if (
        typeof token !== "string" ||
        !held.has(token) ||
        !money(row.actualMicrousd) ||
        !money(row.releasedMicrousd) ||
        row.actualMicrousd + row.releasedMicrousd !== held.get(token)
      ) {
        throw new BudgetError({ message: "invalid historical settlement" });
      }
      settled += row.actualMicrousd;
      held.delete(token);
    }
  }
  const uncertain = [...held.values()].reduce((sum, amount) => sum + amount, 0);
  if (!money(uncertain) || !money(settled) || uncertain < 7251456) {
    throw new BudgetError({ message: "historical uncertainty hold missing" });
  }
  return { uncertain, settled };
}

export function createVerificationBudget(params: {
  readonly store: Pick<Store, "read" | "append">;
  readonly requireOwner: (
    records: Array<StateRecord>,
    key: string,
    runId: string,
  ) => unknown;
  readonly now?: NowFn;
}) {
  const { store, requireOwner, now = defaultNow } = params;

  function owned(records: Array<StateRecord>, bound: BoundVerificationIdentity) {
    requireOwner(records, bound.admission_key, bound.run_id);
    const reservations = records.filter(
      (row) => row.stage === "verification_reserved",
    );
    const current = now().getTime();
    if (
      reservations.length !== 1 ||
      !same(reservations[0], bound as unknown as Record<string, unknown>) ||
      reservations[0].amountMicrousd !== PROFILE.reserveMicrousd ||
      typeof reservations[0].valid_until !== "number" ||
      !Number.isFinite(reservations[0].valid_until) ||
      !Number.isFinite(current) ||
      current < Date.parse(PROFILE.periodStart) ||
      current >= Math.min(reservations[0].valid_until, Date.parse(PROFILE.periodEnd))
    ) {
      throw new BudgetError({
        message: "verification reservation unavailable",
      });
    }
  }

  async function reserve(
    options: VerificationIdentityOptions & { readonly evidence: unknown },
  ): Promise<{
    readonly reservedMicrousd: number;
    readonly profileSha256: string;
    readonly validUntil: number;
  }> {
    const bound = identity(options);
    const evidence = billingEvidence(options.evidence, now().getTime());
    const result = await store.append<{
      readonly reservedMicrousd: number;
      readonly profileSha256: string;
      readonly validUntil: number;
    }>((records) => {
      billingEvidence(evidence, now().getTime());
      requireOwner(records, bound.admission_key, bound.run_id);
      if (records.some((row) => row.stage === "verification_reserved")) {
        throw new BudgetError({
          message: "verification approval already consumed",
        });
      }
      const { uncertain, settled } = historicalLiability(records);
      if (
        evidence.actualMicrousd < settled ||
        uncertain + evidence.actualMicrousd + PROFILE.reserveMicrousd >
          PROFILE.periodMicrousd
      ) {
        throw new BudgetError({
          message: "verification period capacity unavailable",
        });
      }
      const validUntil = Math.min(
        Date.parse(evidence.checkedAt) + 3600000,
        Date.parse(PROFILE.periodEnd),
      );
      return {
        append: [
          {
            stage: "verification_reserved",
            ...bound,
            amountMicrousd: PROFILE.reserveMicrousd,
            evidence_sha256: sha256(canonicalJson(evidence)),
            valid_until: validUntil,
          },
        ],
        value: {
          reservedMicrousd: PROFILE.reserveMicrousd,
          profileSha256: PROFILE_SHA256,
          validUntil,
        },
      };
    });
    return result.value!;
  }

  async function claimTriage(
    options: VerificationIdentityOptions & {
      readonly slot: number;
      readonly requestSha256: string;
    },
  ): Promise<{ readonly claimed: true }> {
    const bound = identity(options);
    if (
      !isTriageClaim({
        slot: options.slot,
        requestSha256: options.requestSha256,
      })
    ) {
      throw new BudgetError({ message: "invalid verification triage claim" });
    }
    await store.append((records) => {
      owned(records, bound);
      const claims = records.filter(
        (row) => row.stage === "verification_triage_claimed",
      );
      if (
        claims.length >= PROFILE.triageRequests ||
        claims.some(
          (row) =>
            row.slot === options.slot ||
            row.request_sha256 === options.requestSha256,
        )
      ) {
        throw new BudgetError({
          message: "verification triage already claimed",
        });
      }
      return {
        append: [
          {
            stage: "verification_triage_claimed",
            ...bound,
            slot: options.slot,
            request_sha256: options.requestSha256,
          },
        ],
      };
    });
    return { claimed: true };
  }

  async function assertReport(
    options: VerificationIdentityOptions,
  ): Promise<{ readonly verified: true }> {
    const bound = identity(options);
    owned((await store.read()).records, bound);
    return { verified: true };
  }

  return { reserve, claimTriage, assertReport };
}
