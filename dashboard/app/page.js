import Link from "next/link";
import { configured, rpc, SERVICES } from "../lib/gtm";

export const dynamic = "force-dynamic";

export default async function Home() {
  let keys = [], error = "";
  if (configured()) {
    try { keys = await rpc("gtm_list_keys"); } catch (e) { error = e.message; }
  } else {
    error = "The dashboard isn't connected to its database yet.";
  }
  const have = new Set(keys.map((k) => k.name.replace(/_API_KEY.*/, "_API_KEY")));
  const missing = SERVICES.filter((s) => s.required && !have.has(s.id));

  return (
    <>
      <h1>Welcome</h1>
      <p className="lead">This is the control panel for your outbound engine.</p>
      {error && <p className="msg err">{error}</p>}

      <section className="card">
        <h2>Step 1: add your API keys</h2>
        {missing.length === 0 && !error ? (
          <p className="ok">✓ All the required keys are saved.</p>
        ) : (
          <p>Still needed: {missing.map((s) => s.name).join(", ")}.</p>
        )}
        <Link className="button" href="/settings">Open Settings</Link>
      </section>

      <section className="card muted">
        <h2>Coming next</h2>
        <ul>
          <li>Clients and campaigns: fill in a client&apos;s details, read and approve what the engine writes.</li>
          <li>Leads: see the people found and download them as a spreadsheet.</li>
          <li>Launch and health: start and pause campaigns, and see how sending is going.</li>
          <li>Treg spend: how much has been spent and the average per 1,000 leads.</li>
        </ul>
      </section>
    </>
  );
}
