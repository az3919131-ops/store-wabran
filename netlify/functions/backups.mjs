// Lists and serves the saved backups to IltizamSMART («الإعدادات ← النسخ الاحتياطي والمساحة»).
// Only callers that send the same ALWABRN_BACKUP_KEY in the X-Backup-Key header get an answer.
import { getStore } from "@netlify/blobs";
import { handleRequest, STORE_NAME } from "../lib/backup-core.mjs";

export default async (req) => handleRequest(req, { store: getStore(STORE_NAME), key: process.env.ALWABRN_BACKUP_KEY });
