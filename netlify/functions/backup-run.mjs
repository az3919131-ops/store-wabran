// Every evening at 22:30 Riyadh time (19:30 UTC, while keepalive still keeps the server awake)
// pull one Excel backup from IltizamSMART and keep it in Netlify Blobs: 30 daily copies plus
// the first copy of each of the last 12 months. Needs ALWABRN_BACKUP_KEY here and on Render.
import { getStore } from "@netlify/blobs";
import { runBackup, STORE_NAME } from "../lib/backup-core.mjs";

export default async () => {
  const result = await runBackup({ store: getStore(STORE_NAME), key: process.env.ALWABRN_BACKUP_KEY });
  console.log(`backup ${JSON.stringify(result)}`);
};

export const config = { schedule: "30 19 * * *" };
