// Contracts for D1 query batching and atomic transition/event coupling.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { LIMITS } from "../src/config.js";
import { pullStatus } from "../src/completion.js";
import { handleDeadLetter, handleDelivery, manualRetry } from "../src/delivery.js";
import { exportPage } from "../src/export.js";
import { publicationId } from "../src/identity.js";
import { publish } from "../src/publication.js";
import { operationStatus } from "../src/status.js";
import { reconcile } from "../src/sweeper.js";
import { seedOperation, sqliteDb } from "./support/sqlite-db.mjs";

const sha = (s) => createHash("sha256").update(s).digest("hex");

function instrumentDb(base, { beforeBatch } = {}) {
  const batches = [];
  const standalone = [];
  let inBatch = false;
  return {
    sqlite: base.sqlite,
    queries: base.queries,
    batches,
    standalone,
    prepare(sql) {
      const stmt = base.prepare(sql);
      const wrap = (inner) => ({
        sql,
        bind(...params) {
          inner.bind(...params);
          return this;
        },
        all() {
          if (!inBatch) standalone.push({ op: "all", sql });
          return inner.all();
        },
        first() {
          if (!inBatch) standalone.push({ op: "first", sql });
          return inner.first();
        },
        run() {
          if (!inBatch) standalone.push({ op: "run", sql });
          return inner.run();
        },
      });
      return wrap(stmt);
    },
    async batch(statements) {
      if (beforeBatch) await beforeBatch(statements);
      batches.push(statements.map((s) => s.sql));
      inBatch = true;
      try {
        return await base.batch(statements);
      } finally {
        inBatch = false;
      }
    },
  };
}

async function withFetch(handler, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = handler;
  try {
    return await fn();
  } finally {
    globalThis.fetch = original;
  }
}

test("exportPage reads all page operations and earliest coverage in a single db.batch call", async () => {
  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    const sharedKey = "https://example.test/shared";
    const sharedContent = sha("shared-body");
    const addRevision = db.sqlite.prepare(
      `INSERT INTO article_revisions (article_key, content_sha256, title, source, first_operation_id, created_at, content_kind, content_bytes)
       VALUES (?, ?, ?, 'Example', ?, ?, 'article', 42) ON CONFLICT (article_key, content_sha256) DO NOTHING`,
    );
    const addOpArticle = db.sqlite.prepare(
      "INSERT INTO operation_articles (operation_id, position, article_key, content_sha256, executed) VALUES (?, ?, ?, ?, ?)",
    );
    const addArtifact = db.sqlite.prepare(
      "INSERT INTO artifacts (artifact_sha256, first_operation_id, file_count, total_bytes, manifest_sha256, verified_at) VALUES (?, ?, 1, 10, ?, ?)",
    );
    const addPublication = db.sqlite.prepare(
      `INSERT INTO publications (publication_id, target, artifact_sha256, operation_id, candidate_seq, state, receipt, created_at, updated_at, authority)
       VALUES (?, ?, ?, ?, ?, 'published', ?, ?, ?, 'publisher')`,
    );
    const addConflict = db.sqlite.prepare(
      `INSERT INTO identity_conflicts (pipeline, source_revision, refused_fingerprint, existing_operation_id, observation_nonce, observed_at)
       VALUES ('reports', ?, ?, ?, ?, ?)`,
    );

    const opIds = [];
    for (let i = 0; i < 5; i += 1) {
      const id = sha(`export-op-${i}`);
      const artifact = sha(`export-art-${i}`);
      const uniqueKey = `https://example.test/unique/${i}`;
      const uniqueContent = sha(`unique-body-${i}`);
      opIds.push(id);
      seedOperation(db, id, {
        source_revision: `rev-${i}`,
        fingerprint: sha(`snap-${i}`),
        state: "completed",
        artifact_sha256: artifact,
        executed_count: 2,
        execution_id: `exec-${i}`,
        run_id: `run-${i}`,
        run_state: "succeeded",
        created_at: 1000 + i * 100,
        updated_at: 2000 + i * 100,
      });
      addRevision.run(sharedKey, sharedContent, "Shared", id, 1000 + i * 100);
      addRevision.run(uniqueKey, uniqueContent, `Unique ${i}`, id, 1000 + i * 100);
      addOpArticle.run(id, 0, sharedKey, sharedContent, 1);
      addOpArticle.run(id, 1, uniqueKey, uniqueContent, 1);
      addArtifact.run(artifact, id, sha(`manifest-${i}`), 1500 + i * 100);
      addPublication.run(
        sha(`pub-${i}`),
        `site-${i}`,
        artifact,
        id,
        i + 1,
        JSON.stringify({ receipt_id: `r-${i}`, remote_version: 1 }),
        1600 + i,
        1600 + i,
      );
      if (i === 2) addConflict.run(`rev-${i}`, sha("conflict-snap"), id, `nonce-${i}`, 1700);
    }

    db.batches.length = 0;
    db.standalone.length = 0;
    const page = await exportPage(db, { after: 0, limit: 25 });

    assert.equal(db.batches.length, 1, "entire page reads through one db.batch call");
    assert.equal(db.batches[0].length, 5 * 6 + 1, "6 statements per operation plus earliest coverage query");
    assert.ok(
      db.standalone.every((q) => q.sql.includes("FROM export_changes")),
      `unexpected standalone queries outside touchedOperations: ${JSON.stringify(db.standalone)}`,
    );

    const sources = page.records.filter((r) => r.record_type === "source_revision");
    const runs = page.records.filter((r) => r.record_type === "run");
    assert.equal(sources.length, 6, "shared source_revision is emitted once across the page");
    assert.deepEqual(runs.map((r) => r.run.operation_id), opIds, "runs stay in exact operations order");
    assert.equal(runs[2].identity_conflicts.length, 1);
    assert.equal(page.coverage.earliest_admitted_at, new Date(1000).toISOString());
    assert.equal(page.has_more, false);
    for (const record of page.records) {
      const { record_sha256: digest, ...body } = record;
      assert.equal(digest, sha(JSON.stringify(body)));
    }

    // Empty page after the final cursor still executes a single batch and keeps coverage.
    db.batches.length = 0;
    db.standalone.length = 0;
    const tail = await exportPage(db, { after: page.next_cursor, limit: 25 });
    assert.equal(db.batches.length, 1);
    assert.equal(db.batches[0].length, 1);
    assert.deepEqual(tail.records, []);
    assert.equal(tail.has_more, false);
    assert.equal(tail.next_cursor, page.next_cursor);
    assert.equal(tail.coverage.earliest_admitted_at, new Date(1000).toISOString());
  } finally {
    db.sqlite.close();
  }
});

test("exportPage handles an empty store in one batch with null earliest coverage", async () => {
  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    const page = await exportPage(db, { after: 0, limit: 10 });
    assert.equal(db.batches.length, 1);
    assert.deepEqual(page.records, []);
    assert.equal(page.has_more, false);
    assert.equal(page.next_cursor, 0);
    assert.equal(page.coverage.earliest_admitted_at, null);
  } finally {
    db.sqlite.close();
  }
});

test("operationStatus executes one db.batch with no per-target N+1 queries and preserves target order", async () => {
  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    const opId = sha("status-op");
    const artifact = sha("status-artifact");
    seedOperation(db, opId, { state: "completed", artifact_sha256: artifact, executed_count: 2 });
    const row = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(opId);

    for (let i = 0; i < 3; i += 1) {
      db.sqlite
        .prepare("INSERT INTO operation_articles (operation_id, position, article_key, content_sha256) VALUES (?, ?, ?, ?)")
        .run(opId, i, `https://example.test/status/${i}`, sha(`status-art-${i}`));
    }
    const addTarget = db.sqlite.prepare(
      `INSERT INTO targets (target, last_good_artifact, last_good_operation, last_good_seq, last_good_publication_id, remote_version, active_publication_id, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, NULL, 100)`,
    );
    const addPub = db.sqlite.prepare(
      `INSERT INTO publications (publication_id, target, artifact_sha256, operation_id, candidate_seq, state, receipt, created_at, updated_at, authority)
       VALUES (?, ?, ?, ?, ?, 'published', ?, 100, 100, ?)`,
    );
    const pZeta = sha("pub-zeta");
    const pAlpha = sha("pub-alpha");
    const pZetaObs = sha("pub-zeta-obs");
    const pGhost = sha("pub-ghost");
    addTarget.run("zeta", artifact, opId, 1, pZeta, 4);
    addTarget.run("alpha", artifact, opId, 2, pAlpha, 2);
    // Order by candidate_seq, publication_id: zeta (1), alpha (2), zeta observed (3, duplicate target), ghost observed (4, no targets row).
    addPub.run(pZeta, "zeta", artifact, opId, 1, JSON.stringify({ receipt_id: "r-z", remote_version: 4 }), "publisher");
    addPub.run(pAlpha, "alpha", artifact, opId, 2, JSON.stringify({ receipt_id: "r-a", remote_version: 2 }), "publisher");
    addPub.run(pZetaObs, "zeta", artifact, opId, 3, JSON.stringify({ authority: "observed", observed_at: "2026-11-08T00:00:00Z" }), "observed");
    addPub.run(pGhost, "ghost-target", artifact, opId, 4, JSON.stringify({ authority: "observed", observed_at: "2026-11-08T00:00:00Z" }), "observed");

    db.batches.length = 0;
    db.standalone.length = 0;
    const status = await operationStatus(db, row);

    assert.equal(db.batches.length, 1, "operationStatus runs in a single db.batch");
    assert.equal(db.batches[0].length, 3);
    assert.equal(db.standalone.length, 0, `expected zero standalone queries, got ${JSON.stringify(db.standalone)}`);
    assert.ok(
      !db.queries.some((sql) => /SELECT \* FROM targets WHERE target = \?/i.test(sql)),
      "no per-target N+1 lookup query",
    );
    assert.equal(status.operation.admitted_articles, 3);
    assert.deepEqual(status.publications.map((p) => p.publication_id), [pZeta, pAlpha, pZetaObs, pGhost]);
    assert.equal(status.targets.length, 3, "distinct targets in first-seen publication order");
    assert.deepEqual(status.targets.map((t) => (t === null ? null : [t.target, t.remote_version])), [
      ["zeta", 4],
      ["alpha", 2],
      null,
    ]);

    // Operation without publications still runs in one batch with empty lists.
    const bareId = sha("status-bare");
    seedOperation(db, bareId, { state: "admitted" });
    const bareRow = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(bareId);
    db.batches.length = 0;
    db.standalone.length = 0;
    const bare = await operationStatus(db, bareRow);
    assert.equal(db.batches.length, 1);
    assert.equal(db.standalone.length, 0);
    assert.deepEqual([bare.operation.admitted_articles, bare.publications, bare.targets], [0, [], []]);
  } finally {
    db.sqlite.close();
  }
});

test("completion fail couples state transition and event in one batch without duplicate events on stale replay", async () => {
  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    const opId = sha("completion-fail");
    seedOperation(db, opId, { state: "submitted", execution_id: "exec-1", run_id: "run-1", version: 3 });
    const row = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(opId);
    const settings = { EXECUTION_URL: "http://execution.invalid", EXECUTION_TOKEN: "tok", CALL_TIMEOUT_MS: 2000 };

    await withFetch(
      async () => new Response(JSON.stringify({ reason: "binding_mismatch", terminal: true }), { status: 409 }),
      async () => {
        db.batches.length = 0;
        db.standalone.length = 0;
        const first = await pullStatus({ PRODUCT_DB: db }, settings, row);
        assert.equal(first, "failed");
        assert.equal(db.batches.length, 1);
        assert.equal(db.standalone.length, 0);
        const events = db.sqlite.prepare("SELECT kind, token FROM events WHERE operation_id = ?").all(opId);
        assert.deepEqual(events.map((e) => ({ ...e })), [{ kind: "failed", token: "binding_mismatch" }]);

        // Stale caller replaying with the old row version writes no second event.
        db.batches.length = 0;
        db.standalone.length = 0;
        const stale = await pullStatus({ PRODUCT_DB: db }, settings, row);
        assert.equal(stale, "stale");
        assert.equal(db.batches.length, 1);
        assert.equal(db.standalone.length, 0);
        assert.equal(db.sqlite.prepare("SELECT count(*) AS n FROM events WHERE operation_id = ?").get(opId).n, 1);
      },
    );
  } finally {
    db.sqlite.close();
  }
});

test("sweeper resend exhaustion couples dead_letter update and event atomically and suppresses stale duplicates", async () => {
  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    const opId = sha("sweeper-exhaust");
    seedOperation(db, opId, { state: "admitted", send_attempts: LIMITS.maxSendAttempts, next_send_at: 0, version: 2 });
    const settings = { executionConfigured: true, publisherConfigured: false, ENQUEUED_STALE_MS: 3000, SEND_BACKOFF_BASE_MS: 10 };

    db.batches.length = 0;
    const counts = await reconcile({ PRODUCT_DB: db }, settings, "manual");
    assert.equal(counts.exhausted, 1);
    assert.equal(db.batches.length, 1, "exhaustion update and dead_letter event execute in one batch");
    const row = db.sqlite.prepare("SELECT state, reason FROM operations WHERE operation_id = ?").get(opId);
    assert.deepEqual({ ...row }, { state: "dead_letter", reason: "send_exhausted" });
    const deadEvents = db.sqlite.prepare("SELECT kind, token FROM events WHERE operation_id = ? AND kind = 'dead_letter'").all(opId);
    assert.deepEqual(deadEvents.map((e) => ({ ...e })), [{ kind: "dead_letter", token: "send_exhausted" }]);
  } finally {
    db.sqlite.close();
  }

  // Concurrent race: another writer advances version before the exhaustion batch commits.
  const rawRace = await sqliteDb();
  const opId = sha("sweeper-race");
  let raced = false;
  const raceDb = instrumentDb(rawRace, {
    beforeBatch(statements) {
      if (!raced && statements[0]?.sql.includes("reason = 'send_exhausted'")) {
        raced = true;
        rawRace.sqlite.prepare("UPDATE operations SET version = version + 1 WHERE operation_id = ?").run(opId);
      }
    },
  });
  try {
    seedOperation(raceDb, opId, { state: "admitted", send_attempts: LIMITS.maxSendAttempts, next_send_at: 0, version: 1 });
    const settings = { executionConfigured: true, publisherConfigured: false, ENQUEUED_STALE_MS: 3000, SEND_BACKOFF_BASE_MS: 10 };
    const counts = await reconcile({ PRODUCT_DB: raceDb }, settings, "manual");
    assert.equal(counts.exhausted, 0);
    assert.equal(raceDb.sqlite.prepare("SELECT state FROM operations WHERE operation_id = ?").get(opId).state, "admitted");
    assert.equal(raceDb.sqlite.prepare("SELECT count(*) AS n FROM events WHERE operation_id = ? AND kind = 'dead_letter'").get(opId).n, 0);
  } finally {
    raceDb.sqlite.close();
  }
});

test("manualRetry couples retry update and event in one batch and emits no event on version conflict", async () => {
  const settings = { executionConfigured: true, SEND_BACKOFF_BASE_MS: 10 };
  const opId = sha("manual-retry-op");

  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    seedOperation(db, opId, { state: "dead_letter", reason: "delivery_exhausted", delivery_generation: 1, retry_rounds: 0, version: 4 });
    db.batches.length = 0;
    const outcome = await manualRetry({ PRODUCT_DB: db, ADMISSIONS: { send: async () => {} } }, settings, opId);
    assert.equal(outcome.status, 202);
    assert.equal(db.batches.length, 1);
    assert.equal(outcome.operation.delivery_generation, 2);
    const events = db.sqlite.prepare("SELECT kind, detail FROM events WHERE operation_id = ?").all(opId);
    assert.deepEqual(events.map((e) => ({ ...e })), [{ kind: "manual_retry", detail: JSON.stringify({ generation: 2 }) }]);
  } finally {
    db.sqlite.close();
  }

  // Concurrent conflict: version advances before manualRetry's batch runs.
  const rawRace = await sqliteDb();
  let raced = false;
  const raceDb = instrumentDb(rawRace, {
    beforeBatch(statements) {
      if (!raced && statements[0]?.sql.includes("retry_rounds = retry_rounds + 1")) {
        raced = true;
        rawRace.sqlite.prepare("UPDATE operations SET version = version + 1 WHERE operation_id = ?").run(opId);
      }
    },
  });
  try {
    seedOperation(raceDb, opId, { state: "dead_letter", reason: "delivery_exhausted", delivery_generation: 1, retry_rounds: 0, version: 4 });
    const conflict = await manualRetry({ PRODUCT_DB: raceDb, ADMISSIONS: { send: async () => {} } }, settings, opId);
    assert.deepEqual(conflict, { status: 409, body: { error: "retry_conflict" } });
    assert.equal(raceDb.sqlite.prepare("SELECT count(*) AS n FROM events WHERE operation_id = ? AND kind = 'manual_retry'").get(opId).n, 0);
  } finally {
    raceDb.sqlite.close();
  }
});

test("delivery settleClaim, transient release, and handleDeadLetter couple updates and events in one batch", async () => {
  const settings = {
    executionConfigured: true,
    EXECUTION_URL: "http://execution.invalid",
    EXECUTION_TOKEN: "tok",
    CALL_TIMEOUT_MS: 2000,
    QUEUE_RETRY_DELAY_S: 1,
    claimMs: 1000,
    SEND_BACKOFF_BASE_MS: 10,
  };

  // 1. settleClaim won vs lost
  const rawSettle = await sqliteDb();
  const settleDb = instrumentDb(rawSettle);
  try {
    const wonId = sha("settle-won");
    seedOperation(settleDb, wonId, { state: "enqueued" });
    settleDb.batches.length = 0;
    const ackWon = await handleDelivery(
      { PRODUCT_DB: settleDb, ARTIFACTS: { get: async () => null } },
      settings,
      { operation_id: wonId, generation: 1 },
    );
    assert.equal(ackWon, "ack");
    assert.equal(settleDb.batches.length, 1);
    assert.deepEqual(
      settleDb.sqlite.prepare("SELECT kind, token FROM events WHERE operation_id = ?").all(wonId).map((e) => ({ ...e })),
      [{ kind: "failed", token: "snapshot_unavailable" }],
    );

    const lostId = sha("settle-lost");
    seedOperation(settleDb, lostId, { state: "enqueued" });
    settleDb.batches.length = 0;
    const ackLost = await handleDelivery(
      {
        PRODUCT_DB: settleDb,
        ARTIFACTS: {
          async get() {
            settleDb.sqlite.prepare("UPDATE operations SET claim_token = 'other-owner' WHERE operation_id = ?").run(lostId);
            return null;
          },
        },
      },
      settings,
      { operation_id: lostId, generation: 1 },
    );
    assert.equal(ackLost, "ack");
    assert.equal(settleDb.batches.length, 1);
    assert.equal(settleDb.sqlite.prepare("SELECT state FROM operations WHERE operation_id = ?").get(lostId).state, "submitting");
    assert.deepEqual(
      settleDb.sqlite.prepare("SELECT kind, token FROM events WHERE operation_id = ?").all(lostId).map((e) => ({ ...e })),
      [{ kind: "settle_lost", token: "snapshot_unavailable" }],
    );
  } finally {
    settleDb.sqlite.close();
  }

  // 2. Transient claim release + execution_transient event
  const rawTransient = await sqliteDb();
  const transientDb = instrumentDb(rawTransient);
  try {
    const id = sha("delivery-transient");
    const payload = new TextEncoder().encode('{"articles":[]}');
    const fp = sha(payload);
    seedOperation(transientDb, id, { state: "enqueued", fingerprint: fp });
    transientDb.batches.length = 0;
    await withFetch(
      async () => new Response(JSON.stringify({ reason: "unavailable" }), { status: 503 }),
      async () => {
        const res = await handleDelivery(
          { PRODUCT_DB: transientDb, ARTIFACTS: { get: async () => ({ arrayBuffer: async () => payload.buffer }) } },
          settings,
          { operation_id: id, generation: 1 },
        );
        assert.deepEqual(res, { retry: 1 });
        assert.equal(transientDb.batches.length, 1);
        assert.equal(transientDb.sqlite.prepare("SELECT state FROM operations WHERE operation_id = ?").get(id).state, "enqueued");
        assert.deepEqual(
          transientDb.sqlite.prepare("SELECT kind, token FROM events WHERE operation_id = ?").all(id).map((e) => ({ ...e })),
          [{ kind: "execution_transient", token: "execution_unavailable" }],
        );
      },
    );
  } finally {
    transientDb.sqlite.close();
  }

  // 3. handleDeadLetter corroborated exhaustion + deduplicated stale replay
  const rawDlq = await sqliteDb();
  const dlqDb = instrumentDb(rawDlq);
  try {
    const id = sha("dlq-batch");
    seedOperation(dlqDb, id, { state: "enqueued", send_attempts: LIMITS.maxSendAttempts, delivery_generation: 1 });
    dlqDb.batches.length = 0;
    await handleDeadLetter({ PRODUCT_DB: dlqDb }, settings, { operation_id: id, generation: 1 });
    assert.equal(dlqDb.batches.length, 1);
    assert.equal(dlqDb.sqlite.prepare("SELECT state FROM operations WHERE operation_id = ?").get(id).state, "dead_letter");
    assert.deepEqual(
      dlqDb.sqlite.prepare("SELECT kind, token, detail FROM events WHERE operation_id = ? ORDER BY id").all(id).map((e) => ({ ...e })),
      [{ kind: "dead_letter", token: "delivery_exhausted", detail: JSON.stringify({ generation: 1 }) }],
    );

    // Replayed DLQ messages emit a single deduplicated stale_dead_letter event and never duplicate dead_letter.
    dlqDb.batches.length = 0;
    await handleDeadLetter({ PRODUCT_DB: dlqDb }, settings, { operation_id: id, generation: 1 });
    await handleDeadLetter({ PRODUCT_DB: dlqDb }, settings, { operation_id: id, generation: 1 });
    assert.equal(dlqDb.batches.length, 2);
    assert.deepEqual(
      dlqDb.sqlite.prepare("SELECT kind, token, detail FROM events WHERE operation_id = ? ORDER BY id").all(id).map((e) => ({ ...e })),
      [
        { kind: "dead_letter", token: "delivery_exhausted", detail: JSON.stringify({ generation: 1 }) },
        { kind: "stale_dead_letter", token: null, detail: JSON.stringify({ generation: 1 }) },
      ],
    );
  } finally {
    dlqDb.sqlite.close();
  }
});

test("publication refuse, unresolved, and conflict transitions couple state and event in one batch", async () => {
  const settings = {
    publisherConfigured: true,
    PUBLISHER_URL: "http://publisher.invalid",
    PUBLISHER_TOKEN: "tok",
    CALL_TIMEOUT_MS: 2000,
    PUBLICATION_CLAIM_MS: 1500,
  };

  const raw = await sqliteDb();
  const db = instrumentDb(raw);
  try {
    // 1. refuse (stale_candidate)
    const staleOpId = sha("pub-stale-op");
    const staleArtifact = sha("pub-stale-art");
    seedOperation(db, staleOpId, { state: "completed", artifact_sha256: staleArtifact });
    const staleOp = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(staleOpId);
    db.sqlite
      .prepare("INSERT INTO targets (target, last_good_seq, remote_version, updated_at) VALUES ('site-refuse', 10, 1, 1)")
      .run();
    const stalePubId = await publicationId("site-refuse", staleArtifact);

    db.batches.length = 0;
    const refused = await publish({ PRODUCT_DB: db }, settings, staleOp, "site-refuse");
    assert.equal(refused.status, 409);
    assert.equal(refused.body.error, "stale_candidate");
    assert.equal(refused.body.publication.state, "refused");
    assert.ok(
      db.batches.some((b) => b.some((sql) => sql.includes("SET state = 'refused'")) && b.some((sql) => sql.includes("INSERT INTO events"))),
      "refuse couples UPDATE publications and publish_refused event in one batch",
    );
    assert.deepEqual(
      db.sqlite.prepare("SELECT operation_id, subject, kind, token FROM events WHERE subject = ?").all(stalePubId).map((e) => ({ ...e })),
      [{ operation_id: staleOpId, subject: stalePubId, kind: "publish_refused", token: "stale_candidate" }],
    );

    // 2. effect unresolved (transient publisher failure)
    const unresOpId = sha("pub-unres-op");
    const unresArtifact = sha("pub-unres-art");
    seedOperation(db, unresOpId, { state: "completed", artifact_sha256: unresArtifact });
    const unresOp = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(unresOpId);
    const unresPubId = await publicationId("site-unres", unresArtifact);

    await withFetch(
      async () => new Response(JSON.stringify({ error: "unavailable" }), { status: 503 }),
      async () => {
        db.batches.length = 0;
        const outcome = await publish({ PRODUCT_DB: db }, settings, unresOp, "site-unres");
        assert.equal(outcome.status, 202);
        assert.equal(outcome.body.publication.state, "unresolved");
        assert.ok(
          db.batches.some(
            (b) => b.some((sql) => sql.includes("SET state = 'unresolved'")) && b.some((sql) => sql.includes("INSERT INTO events")),
          ),
          "unresolved couples UPDATE publications and publish_unresolved event in one batch",
        );
        const kinds = db.sqlite.prepare("SELECT kind FROM events WHERE subject = ? ORDER BY id").all(unresPubId).map((e) => e.kind);
        assert.deepEqual(kinds, ["publication_claimed", "publish_unresolved"]);
      },
    );

    // 3. effect conflict (409 from publisher)
    const conflictOpId = sha("pub-conflict-op");
    const conflictArtifact = sha("pub-conflict-art");
    seedOperation(db, conflictOpId, { state: "completed", artifact_sha256: conflictArtifact });
    const conflictOp = db.sqlite.prepare("SELECT * FROM operations WHERE operation_id = ?").get(conflictOpId);
    const conflictPubId = await publicationId("site-conflict", conflictArtifact);

    await withFetch(
      async () => new Response(JSON.stringify({ error: "remote_changed" }), { status: 409 }),
      async () => {
        db.batches.length = 0;
        const outcome = await publish({ PRODUCT_DB: db }, settings, conflictOp, "site-conflict");
        assert.equal(outcome.status, 409);
        assert.equal(outcome.body.error, "publish_conflict");
        assert.equal(outcome.body.publication.state, "conflict");
        assert.ok(
          db.batches.some(
            (b) => b.some((sql) => sql.includes("SET state = 'conflict'")) && b.some((sql) => sql.includes("INSERT INTO events")),
          ),
          "conflict release couples target release, publication conflict, and publish_conflict event in one batch",
        );
        const events = db.sqlite
          .prepare("SELECT kind, token FROM events WHERE subject = ? ORDER BY id")
          .all(conflictPubId)
          .map((e) => ({ ...e }));
        assert.deepEqual(events, [
          { kind: "publication_claimed", token: null },
          { kind: "publish_conflict", token: "remote_changed" },
        ]);
      },
    );
  } finally {
    db.sqlite.close();
  }
});
