import { test } from "node:test";
import assert from "node:assert/strict";
import { runBackup, handleRequest, namesToDelete, riyadhDate, sameKey } from "../lib/backup-core.mjs";

function memoryStore() {
  const m = new Map();
  return {
    m,
    async set(k, v, o) { m.set(k, { v, meta: o?.metadata || {} }); },
    async get(k) { const e = m.get(k); return e ? e.v.buffer.slice(e.v.byteOffset, e.v.byteOffset + e.v.byteLength) : null; },
    async getMetadata(k) { const e = m.get(k); return e ? { metadata: e.meta } : null; },
    async list() { return { blobs: [...m.keys()].map((key) => ({ key })) }; },
    async delete(k) { m.delete(k); },
  };
}
const xlsx = () => new Uint8Array([0x50, 0x4b, ...new Array(200).fill(1)]);
const okFetch = (status = 200, body = xlsx()) => async (_u, opts) => {
  okFetch.lastKey = opts.headers["X-Backup-Key"];
  return new Response(body, { status });
};

test("riyadh date rolls over at 21:00 UTC", () => {
  assert.equal(riyadhDate(new Date("2026-12-27T20:59:00Z")), "2026-12-27");
  assert.equal(riyadhDate(new Date("2026-12-27T21:00:00Z")), "2026-12-28");
});

test("constant-time key check", () => {
  assert.equal(sameKey("abc", "abc"), true);
  assert.equal(sameKey("abc", "abd"), false);
  assert.equal(sameKey("abc", "ab"), false);
  assert.equal(sameKey("", ""), false);
  assert.equal(sameKey("abc", null), false);
});

test("backup is stored under the Riyadh day and sends the key", async () => {
  const store = memoryStore();
  const r = await runBackup({ store, fetchImpl: okFetch(), key: "K", now: new Date("2026-12-27T19:30:00Z") });
  assert.equal(r.ok, true);
  assert.equal(r.name, "backup-2026-12-27.xlsx");
  assert.equal(okFetch.lastKey, "K");
  assert.equal(store.m.get("backup-2026-12-27.xlsx").meta.size, 202);
});

test("no key, server error or non-Excel answer stores nothing", async () => {
  const store = memoryStore();
  assert.equal((await runBackup({ store, fetchImpl: okFetch(), key: "" })).ok, false);
  assert.equal((await runBackup({ store, fetchImpl: okFetch(403), key: "K" })).ok, false);
  assert.equal((await runBackup({ store, fetchImpl: okFetch(200, new Uint8Array(300)), key: "K" })).ok, false);
  const down = async () => { throw new TypeError("fetch failed"); };
  assert.equal((await runBackup({ store, fetchImpl: down, key: "K" })).ok, false);
  assert.equal(store.m.size, 0);
});

test("retention keeps 30 days and the first copy of each month for a year", () => {
  const now = new Date("2026-12-27T19:30:00Z");
  const names = [];
  for (let i = 0; i < 400; i++) names.push(`backup-${riyadhDate(new Date(now.getTime() - i * 86400000))}.xlsx`);
  const del = new Set(namesToDelete(names, now));
  const kept = names.filter((n) => !del.has(n));
  assert.ok(kept.includes("backup-2026-12-27.xlsx"));
  assert.ok(kept.includes("backup-2026-11-28.xlsx"));      // within 30 days
  assert.ok(!kept.includes("backup-2026-11-15.xlsx"));     // older, not first of month
  assert.ok(kept.includes("backup-2026-06-01.xlsx"));      // first of a recent month
  assert.ok(!kept.includes("backup-2025-11-24.xlsx"));     // the oldest copy (Nov 2025) is past 12 months
  assert.ok(kept.length >= 30 && kept.length <= 30 + 13);
});

test("list and download need the key", async () => {
  const store = memoryStore();
  await runBackup({ store, fetchImpl: okFetch(), key: "K", now: new Date("2026-12-27T19:30:00Z") });
  const base = "https://x.netlify.app/.netlify/functions/backups";
  assert.equal((await handleRequest(new Request(base + "?list=1"), { store, key: "K" })).status, 403);
  assert.equal((await handleRequest(new Request(base + "?list=1", { headers: { "X-Backup-Key": "bad" } }), { store, key: "K" })).status, 403);
  assert.equal((await handleRequest(new Request(base + "?list=1", { headers: { "X-Backup-Key": "K" } }), { store, key: "" })).status, 403);
  const list = await handleRequest(new Request(base + "?list=1", { headers: { "X-Backup-Key": "K" } }), { store, key: "K" });
  const { items } = await list.json();
  assert.deepEqual(items.map((i) => i.name), ["backup-2026-12-27.xlsx"]);
  const file = await handleRequest(new Request(base + "?file=backup-2026-12-27.xlsx", { headers: { "X-Backup-Key": "K" } }), { store, key: "K" });
  assert.equal(file.status, 200);
  assert.equal((await file.arrayBuffer()).byteLength, 202);
  const bad = await handleRequest(new Request(base + "?file=../secret", { headers: { "X-Backup-Key": "K" } }), { store, key: "K" });
  assert.equal(bad.status, 400);
});
