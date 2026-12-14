// Keeps IltizamSMART awake: Render's free plan puts the server to sleep after 15 minutes
// without visits, which makes the first opening slow (about a minute). Netlify calls this
// every 10 minutes so the system stays ready. It only reads the public login page.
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

export const config = { schedule: "*/10 * * * *" };
