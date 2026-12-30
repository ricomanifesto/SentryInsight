// Who may call each route, and what happens while a service is not configured.
// Requests go through the real router with synthetic tokens and local storage.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { test } from "node:test";
import worker from "../src/index.js";
import { route } from "../src/router.js";
import { seedOperation, sqliteDb } from "./support/sqlite-db.mjs";

const ROLES = ["admit", "read", "publish", "operate", "export", "project"];
const ID = "a".repeat(64);
const ARTIFACT = "c".repeat(64);
const token = (name) => `synthetic-${name}-token-0123456789`;
const caller = (principal, roles) => ({
  principal, roles, token_sha256: createHash("sha256").update(token(principal)).digest("hex"),
});
// For each role, one caller that has only this role and one that has all others.
const CALLERS = ROLES.flatMap((role) => [
  caller(`only-${role}`, [role]),
  caller(`not-${role}`, ROLES.filter((other) => other !== role)),
]);

// Bindings that count every use, with neither upstream service configured.
async function world(t, callers = CALLERS) {
  const db = await sqliteDb();
  t.after(() => db.sqlite.close());
  const uses = [];
  const binding = (name, methods) => Object.fromEntries(
    Object.entries(methods).map(([method, result]) => [method, async () => { uses.push(`${name}.${method}`); return result; }]),
  );
  t.mock.method(globalThis, "fetch", async () => { uses.push("fetch"); return new Response("{}", { status: 503 }); });
  const env = {
    AUTH_PRINCIPALS: JSON.stringify(callers),
    PRODUCT_DB: db,
    ARTIFACTS: binding("artifacts", { get: null, put: {}, head: null }),
    ADMISSIONS: binding("queue", { send: undefined }),
  };
  const call = async (method, path, who, body = "{}") => {
    const headers = who ? { authorization: `Bearer ${token(who)}` } : {};
    const response = await route(new Request(`https://example.test${path}`, {
      method, headers, ...(method === "GET" ? {} : { body }),
    }), env);
    return { status: response.status, body: await response.json() };
  };
  return { db, env, uses, call };
}

const rows = (db, table) => db.sqlite.prepare(`SELECT * FROM ${table}`).all().map((row) => ({ ...row }));

// The answer is what the handler itself says, so it shows that the role was enough.
const EXPECTED = [
  ["POST", "/v1/operations", "admit", 422],
  ["GET", `/v1/operations/${ID}`, "read", 404],
  ["POST", `/v1/operations/${ID}/publish`, "publish", 422],
  ["POST", `/v1/operations/${ID}/retry`, "admit", 404],
  ["POST", "/v1/reconcile", "operate", 200],
  ["GET", "/v1/targets/site", "read", 404],
  ["GET", `/v1/artifacts/${ID}`, "read", 404],
  ["GET", `/v1/artifacts/${ID}/files/index.md`, "read", 404],
  ["PUT", "/v1/pipelines/reports", "operate", 422],
  ["PUT", "/v1/schedules/daily", "operate", 422],
  ["PUT", "/v1/schedules/daily/sources", "admit", 422],
  ["PUT", `/v1/projections/blobs/${ID}`, "project", 422],
  ["POST", "/v1/projections", "project", 422],
  ["POST", "/v1/projections/publications", "project", 422],
  ["GET", "/v1/export", "export", 200],
  ["GET", `/v1/export/sources/${ID}/0`, "export", 404],
  ["GET", `/v1/export/artifacts/${ID}`, "export", 404],
  ["GET", `/v1/export/artifacts/${ID}/files/index.md`, "export", 404],
];

// For an unknown path the router tries the pattern of every route, after those
// of the request's method. This reads that list. A path that is handled outside
// the route table, as /healthz is, does not appear in it.
test("the routes below are all the routes of the table", async (t) => {
  const unknown = "/an-unknown-path";
  const tried = [];
  const original = RegExp.prototype.test;
  t.mock.method(RegExp.prototype, "test", function record(value) {
    if (value === unknown) tried.push(this);
    return original.call(this, value);
  });
  const patterns = async (method) => {
    tried.length = 0;
    assert.equal((await route(new Request(`https://example.test${unknown}`, { method }), {})).status, 404);
    return [...tried];
  };
  const all = await patterns("UNKNOWN");
  const routes = [];
  for (const method of ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]) {
    const own = await patterns(method);
    for (const pattern of own.slice(0, own.length - all.length)) routes.push({ method, pattern });
  }
  t.mock.restoreAll();
  assert.equal(routes.length, all.length, "every route has a method that is tried here");

  const listed = ({ method, pattern }) => EXPECTED
    .filter(([name, path]) => name === method && pattern.test(path)).map(([name, path]) => `${name} ${path}`);
  assert.deepEqual(routes.filter((entry) => listed(entry).length !== 1), [], "each route has one entry");
  assert.deepEqual(routes.flatMap(listed).sort(), EXPECTED.map(([name, path]) => `${name} ${path}`).sort());
});

for (const [method, path, role, answer] of EXPECTED) {
  test(`${method} ${path.replaceAll(ID, "<id>")} needs the ${role} role and no other`, async (t) => {
    const { db, uses, call } = await world(t);
    const refused = await call(method, path, `not-${role}`);
    assert.deepEqual([refused.status, refused.body.error], [403, "forbidden"]);
    for (const stranger of ["unknown", undefined]) {
      const unknown = await call(method, path, stranger);
      assert.deepEqual([unknown.status, unknown.body.error], [401, "unauthenticated"]);
    }
    assert.deepEqual([db.queries, uses], [[], []], "a refused caller reaches no storage");
    assert.equal((await call(method, path, `only-${role}`)).status, answer);
  });
}

test("caller settings with a reserved name, an unknown role or a repeated entry refuse every caller", async (t) => {
  const reader = caller("reader", ["read"]);
  const refusals = {
    "reserved name": [reader, caller("scheduler", ["read"])],
    "unknown role": [reader, caller("other", ["read", "administer"])],
    "no role": [reader, caller("other", [])],
    "repeated token": [reader, { ...reader, principal: "other" }],
    "repeated name": [reader, { ...caller("other", ["read"]), principal: "reader" }],
  };
  const answer = async (callers) => {
    const { db, call } = await world(t, callers);
    const { status, body } = await call("GET", `/v1/operations/${ID}`, "reader");
    t.mock.restoreAll();
    return [status, body.error, db.queries.length];
  };
  assert.deepEqual(await answer([reader, caller("other", ["read"])]), [404, "not_found", 1]);
  for (const [name, callers] of Object.entries(refusals)) {
    assert.deepEqual(await answer(callers), [503, "config_invalid", 0], name);
  }
});

test("nothing is published while no publishing service is configured", async (t) => {
  const { db, uses, call } = await world(t);
  seedOperation(db, ID, { state: "completed", artifact_sha256: ARTIFACT });
  const refused = await call("POST", `/v1/operations/${ID}/publish`, "only-publish", '{"target":"site"}');
  assert.deepEqual([refused.status, refused.body.error], [503, "publisher_unconfigured"]);
  assert.deepEqual([rows(db, "publications"), rows(db, "targets")], [[], []]);

  // A publication left open by an earlier configuration is not looked up either.
  db.sqlite.exec(`INSERT INTO targets (target, active_publication_id, claim_expires_at, updated_at) VALUES ('site', '${ID}', 0, 0);
    INSERT INTO publications (publication_id, target, artifact_sha256, operation_id, candidate_seq, state, created_at, updated_at)
      VALUES ('${ID}', 'site', '${ARTIFACT}', '${ID}', 1, 'unresolved', 0, 0);`);
  const before = rows(db, "publications");
  assert.equal((await call("POST", "/v1/reconcile", "only-operate")).status, 200);
  assert.deepEqual(rows(db, "publications"), before);
  assert.deepEqual(uses, []);
});

test("nothing is admitted, sent or retried while no execution service is configured", async (t) => {
  const { db, env, uses, call } = await world(t);
  seedOperation(db, ID, { state: "dead_letter" });
  seedOperation(db, "d".repeat(64), { state: "admitted" });
  seedOperation(db, "e".repeat(64), { state: "submitted" });
  const before = rows(db, "operations");

  db.sqlite.exec(`INSERT INTO pipelines (pipeline, policy_id, binding_id, state, mode, updated_at)
    VALUES ('reports', 'standard', '${"b".repeat(64)}', 'active', 'execute', 0)`);
  const admitted = await call("POST", "/v1/operations", "only-admit", JSON.stringify({
    schema: "report-control-plane/admission/1", pipeline: "reports", policy_id: "standard", source_revision: "r1",
    articles: [{ title: "T", link: "https://example.test/a", content: "c" }],
  }));
  assert.deepEqual([admitted.status, admitted.body.error], [503, "execution_unconfigured"]);

  const refused = await call("POST", `/v1/operations/${ID}/retry`, "only-admit");
  assert.deepEqual([refused.status, refused.body.error], [503, "execution_unconfigured"]);
  assert.equal((await call("POST", "/v1/reconcile", "only-operate")).status, 200);

  const answers = [];
  const message = {
    body: { operation_id: "d".repeat(64), generation: 1 },
    ack: () => answers.push("ack"),
    retry: () => answers.push("retry"),
  };
  await worker.queue({ queue: "report-admissions", messages: [message] }, env);
  assert.deepEqual(answers, ["retry"], "the message waits in the queue");

  assert.deepEqual(rows(db, "operations"), before);
  assert.deepEqual(uses, []);
});
