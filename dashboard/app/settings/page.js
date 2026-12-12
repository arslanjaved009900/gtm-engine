import { configured, rpc, SERVICES } from "../../lib/gtm";
import { deleteKey, saveKey, saveSettings } from "./actions";

export const dynamic = "force-dynamic";

function when(ts) {
  return new Date(ts).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
}

function label(name) {
  const service = SERVICES.find((s) => name.startsWith(s.id));
  const client = name.slice(service ? service.id.length + 1 : 0).toLowerCase().replace(/_/g, "-");
  return { service: service ? service.name : name, client };
}

export default async function Settings({ searchParams }) {
  const q = await searchParams;
  let keys = [], settings = {}, loadError = "";
  if (!configured()) {
    loadError = "The dashboard isn't connected to its database yet.";
  } else {
    try {
      keys = await rpc("gtm_list_keys");
      for (const s of await rpc("gtm_get_settings")) settings[s.key] = s.value;
    } catch (e) { loadError = e.message; }
  }
  const message = (at) => {
    if (q.at !== at) return null;
    if (q.error) return <p className="msg err">{q.error}</p>;
    if (q.saved === "settings") return <p className="msg ok">✓ Saved.</p>;
    if (q.saved) return <p className="msg ok">✓ Saved. The key is stored encrypted and can&apos;t be shown again.</p>;
    if (q.removed) return <p className="msg ok">✓ Removed {label(q.removed).service} key.</p>;
    return null;
  };

  return (
    <>
      <h1>Settings</h1>
      <p className="lead">
        Paste each key once and press Save. Keys are stored encrypted. After saving, only the
        last four characters are shown, so nobody can copy a key from this page.
      </p>
      {loadError && <p className="msg err">{loadError}</p>}

      <section className="card" id="keys">
        <h2>Saved keys</h2>
        {message("keys")}
        {keys.length === 0 ? (
          <p className="muted-text">No keys saved yet.</p>
        ) : (
          <table>
            <thead><tr><th>Service</th><th>For</th><th>Key ends in</th><th>Saved</th><th></th></tr></thead>
            <tbody>
              {keys.map((k) => {
                const l = label(k.name);
                return (
                  <tr key={k.name}>
                    <td>{l.service}</td>
                    <td>{l.client || "All clients"}</td>
                    <td><code>…{k.last4}</code></td>
                    <td>{when(k.updated_at)}</td>
                    <td>
                      <form action={deleteKey}>
                        <input type="hidden" name="name" value={k.name} />
                        <button className="link danger" type="submit">Remove</button>
                      </form>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </section>

      {SERVICES.map((s) => (
        <section className="card" key={s.id} id={s.id}>
          <h2>{s.name} {s.required ? "" : <span className="tag">optional</span>}</h2>
          <p>{s.does}</p>
          <p className="hint">Where to find it: {s.where}</p>
          {message(s.id)}
          <form action={saveKey} className="keyform">
            <input type="hidden" name="service" value={s.id} />
            <label>
              API key
              <input name="value" type="password" autoComplete="off" spellCheck="false"
                     placeholder={`Paste your ${s.name} key`} required />
            </label>
            <label>
              Only for one client <span className="muted-text">(leave empty to use it for all clients)</span>
              <input name="client" type="text" autoComplete="off" placeholder="e.g. northwind" />
            </label>
            <button type="submit">Save {s.name} key</button>
          </form>
        </section>
      ))}

      <section className="card" id="treg">
        <h2>Treg spending rule</h2>
        <p>
          The engine keeps the <b>average</b> cost of the leads Treg finds under this amount. It
          starts with the cheapest sources and only uses dearer ones once cheap finds have saved
          enough budget.
        </p>
        {message("treg")}
        <form action={saveSettings} className="keyform">
          <label>
            Most I want to pay per 1,000 leads, on average (US$)
            <input name="GTM_TREG_MAX_COST_PER_1000" type="number" step="0.01" min="0.01" max="1000"
                   defaultValue={settings.GTM_TREG_MAX_COST_PER_1000 || "10"} />
          </label>
          <label>
            Most one single lookup may ever cost (US$)
            <input name="GTM_TREG_MAX_PER_LEAD" type="number" step="0.01" min="0.01" max="1000"
                   defaultValue={settings.GTM_TREG_MAX_PER_LEAD || "0.25"} />
          </label>
          <label>
            Where to look for emails
            <select name="GTM_ENRICHERS" defaultValue={settings.GTM_ENRICHERS || "apollo,treg"}>
              <option value="apollo,treg">Apollo first, then Treg for the ones Apollo misses</option>
              <option value="apollo">Apollo only</option>
              <option value="treg">Treg only</option>
            </select>
          </label>
          <button type="submit">Save spending rule</button>
        </form>
      </section>
    </>
  );
}
