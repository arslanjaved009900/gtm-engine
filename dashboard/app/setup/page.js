import { createHash } from "node:crypto";
import { configured, rpc } from "../../lib/gtm";

export const dynamic = "force-dynamic";

export default async function Setup() {
  const token = process.env.GTM_APP_TOKEN || "";
  const missing = ["SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "GTM_APP_TOKEN"].filter((k) => !process.env[k]);
  let connected = false, problem = "";
  if (configured()) {
    try { await rpc("gtm_list_keys"); connected = true; } catch (e) { problem = e.message; }
  }
  const fingerprint = token ? createHash("sha256").update(token).digest("hex") : "";

  return (
    <>
      <h1>Setup</h1>
      {connected ? (
        <section className="card"><p className="ok">✓ Connected to the database. You can add your keys in Settings.</p></section>
      ) : (
        <section className="card">
          {missing.length > 0 && (
            <p className="msg err">Still missing in Vercel → Settings → Environment Variables: {missing.join(", ")}.</p>
          )}
          {token && token.length < 40 && (
            <p className="msg err">GTM_APP_TOKEN is only {token.length} characters. Make it at least 40, then redeploy.</p>
          )}
          {fingerprint && token.length >= 40 && (
            <>
              <p>Send this fingerprint to Claude. It is not your password and can&apos;t be turned back into it.</p>
              <p><code style={{ wordBreak: "break-all", fontSize: 15 }}>{fingerprint}</code></p>
            </>
          )}
          {problem && !missing.length && <p className="hint">Status: waiting for the fingerprint to be registered.</p>}
        </section>
      )}
    </>
  );
}
