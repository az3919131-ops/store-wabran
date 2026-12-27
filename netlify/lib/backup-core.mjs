// Daily backup of IltizamSMART into Netlify Blobs (a store separate from the Odoo server
// and its database). Kept here without Netlify imports so it can be tested with plain Node.
import { timingSafeEqual } from "node:crypto";

export const STORE_NAME = "iltizamsmart-backups";
export const SERVER_URL = "https://alwabrn-inventory.onrender.com/alwabrn/backup/export";
export const KEEP_DAYS = 30;        // every daily copy of the last 30 days
export const KEEP_MONTHS = 12;      // plus the first copy of each of the last 12 months

export function riyadhDate(d = new Date()) {
  return new Date(d.getTime() + 3 * 3600 * 1000).toISOString().slice(0, 10); // UTC+3, no DST
}

export function sameKey(expected, given) {
  if (!expected || !given) return false;
  const a = Buffer.from(String(expected));
  const b = Buffer.from(String(given).trim());
  return a.length === b.length && timingSafeEqual(a, b);
}

function dayOf(name) {
  const m = /^backup-(\d{4}-\d{2}-\d{2})\.xlsx$/.exec(name);
  return m ? m[1] : null;
}

export function namesToDelete(names, now = new Date()) {
  const today = riyadhDate(now);
  const cutoff = riyadhDate(new Date(now.getTime() - KEEP_DAYS * 86400000));
  const monthCutoff = riyadhDate(new Date(now.getTime() - KEEP_MONTHS * 31 * 86400000)).slice(0, 7);
  const dated = names.map((n) => [n, dayOf(n)]).filter(([, d]) => d && d <= today).sort((x, y) => (x[1] < y[1] ? -1 : 1));
  const firstOfMonth = new Set();
  const seen = new Set();
  for (const [n, d] of dated) {
    const month = d.slice(0, 7);
    if (!seen.has(month)) { seen.add(month); firstOfMonth.add(n); }
  }
  return dated
    .filter(([n, d]) => d < cutoff && !(firstOfMonth.has(n) && d.slice(0, 7) >= monthCutoff))
    .map(([n]) => n);
}

export async function runBackup({ store, fetchImpl = fetch, key, serverUrl = SERVER_URL, now = new Date() }) {
  if (!key) return { ok: false, reason: "ALWABRN_BACKUP_KEY is not set" };
  let res;
  try {
    res = await fetchImpl(serverUrl, { method: "POST", headers: { "X-Backup-Key": key }, signal: AbortSignal.timeout(25000) });
  } catch (err) {
    return { ok: false, reason: `server unreachable: ${err.name}` };
  }
  if (res.status !== 200) return { ok: false, reason: `server answered ${res.status}` };
  const body = new Uint8Array(await res.arrayBuffer());
  if (body.length < 100 || body[0] !== 0x50 || body[1] !== 0x4b) return { ok: false, reason: "answer is not an Excel file" };
  const name = `backup-${riyadhDate(now)}.xlsx`;
  await store.set(name, body, { metadata: { size: body.length, uploadedAt: now.toISOString() } });
  const { blobs } = await store.list();
  const removed = namesToDelete(blobs.map((b) => b.key), now);
  for (const n of removed) await store.delete(n);
  return { ok: true, name, size: body.length, removed };
}

const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

export async function handleRequest(req, { store, key }) {
  if (!sameKey(key, req.headers.get("x-backup-key"))) return new Response("forbidden", { status: 403 });
  const url = new URL(req.url);
  if (url.searchParams.get("list")) {
    const { blobs } = await store.list();
    const items = [];
    for (const b of blobs) {
      const meta = (await store.getMetadata(b.key))?.metadata || {};
      items.push({ name: b.key, size: meta.size || 0, uploadedAt: meta.uploadedAt || "" });
    }
    items.sort((a, b) => (a.name < b.name ? 1 : -1));
    return Response.json({ items });
  }
  const file = url.searchParams.get("file");
  if (file) {
    if (!/^backup-\d{4}-\d{2}-\d{2}\.xlsx$/.test(file)) return new Response("bad name", { status: 400 });
    const data = await store.get(file, { type: "arrayBuffer" });
    if (!data) return new Response("not found", { status: 404 });
    return new Response(data, { headers: { "Content-Type": XLSX, "Content-Disposition": `attachment; filename="${file}"`, "Cache-Control": "no-store" } });
  }
  return new Response("use ?list=1 or ?file=NAME", { status: 400 });
}
