import { Schema } from "effect";

export class CompareAndSetLost extends Error {
  readonly _tag = "CompareAndSetLost" as const;

  constructor(message?: string | { readonly message: string }) {
    super(
      typeof message === "string"
        ? message
        : (message?.message ?? "compare-and-set lost"),
    );
    this.name = "CompareAndSetLost";
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export function isCompareAndSetLost(error: unknown): error is CompareAndSetLost {
  return error instanceof CompareAndSetLost;
}

export class SiteConfigError extends Schema.TaggedError<SiteConfigError>()(
  "SiteConfigError",
  {
    message: Schema.String,
  },
) {}

export class InventoryError extends Schema.TaggedError<InventoryError>()(
  "InventoryError",
  {
    message: Schema.String,
  },
) {}

export class DescriptorError extends Schema.TaggedError<DescriptorError>()(
  "DescriptorError",
  {
    message: Schema.String,
  },
) {}

export class GitCommandError extends Schema.TaggedError<GitCommandError>()(
  "GitCommandError",
  {
    message: Schema.String,
    stderr: Schema.optional(Schema.String),
  },
) {}

export class StoreError extends Schema.TaggedError<StoreError>()(
  "StoreError",
  {
    message: Schema.String,
  },
) {}

export class ProofError extends Schema.TaggedError<ProofError>()(
  "ProofError",
  {
    message: Schema.String,
  },
) {}

export class PublisherError extends Schema.TaggedError<PublisherError>()(
  "PublisherError",
  {
    message: Schema.String,
  },
) {}

export class AdmissionError extends Schema.TaggedError<AdmissionError>()(
  "AdmissionError",
  {
    message: Schema.String,
  },
) {}

export class BudgetError extends Schema.TaggedError<BudgetError>()(
  "BudgetError",
  {
    message: Schema.String,
  },
) {}

export class AdapterError extends Schema.TaggedError<AdapterError>()(
  "AdapterError",
  {
    message: Schema.String,
  },
) {}

export class CliError extends Schema.TaggedError<CliError>()(
  "CliError",
  {
    message: Schema.String,
  },
) {}

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === "object" && error !== null && "message" in error) {
    return String((error as { message: unknown }).message);
  }
  return String(error);
}
