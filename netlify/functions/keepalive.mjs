// Keeps IltizamSMART awake: Render's free plan puts the server to sleep after 15 minutes
// without visits, which makes the first opening slow (about a minute). Netlify calls this
// every 10 minutes during working hours so the system stays ready. It only reads the public login page.
export default async () => {
  const url = "https://alwabrn-inventory.onrender.com/web/login";
  const started = Date.now();
  try {
    const res = await fetch(url, { redirect: "manual", signal: AbortSignal.timeout(25000) });
    console.log(`keepalive ${res.status} in ${Date.now() - started} ms`);
  } catch (err) {
    console.log(`keepalive failed after ${Date.now() - started} ms: ${err.name}`);
  }
};

// Every 10 minutes from 06:00 to 22:59 Riyadh time (03:00-19:59 UTC): about 520 server hours a
// month, leaving room in Render's 750 free hours shared with the account's other free service.
export const config = { schedule: "*/10 3-19 * * *" };
