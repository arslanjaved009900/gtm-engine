// Server-only helper: talks to the gtm-engine Supabase project through its locked-down
// functions. The app token never reaches the browser (it has no NEXT_PUBLIC_ prefix and this
// file is only imported by server components and server actions).

const FRIENDLY = {
  "not allowed": "The dashboard isn't connected to the database correctly. Ask for help.",
};

export function configured() {
  return Boolean(process.env.SUPABASE_URL && process.env.SUPABASE_PUBLISHABLE_KEY && process.env.GTM_APP_TOKEN);
}

export async function rpc(fn, args = {}) {
  const res = await fetch(`${process.env.SUPABASE_URL}/rest/v1/rpc/gtmengine_${fn.replace(/^gtm_/, "")}`, {
    method: "POST",
    headers: { apikey: process.env.SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json" },
    body: JSON.stringify({ p_token: process.env.GTM_APP_TOKEN, ...args }),
    cache: "no-store",
  });
  const text = await res.text();
  if (!res.ok) {
    let message = `Something went wrong (error ${res.status}).`;
    try {
      const m = JSON.parse(text).message;
      if (m) message = FRIENDLY[m] || m.charAt(0).toUpperCase() + m.slice(1) + ".";
    } catch {}
    throw new Error(message);
  }
  return text ? JSON.parse(text) : null;
}

export const SERVICES = [
  {
    id: "ANTHROPIC_API_KEY",
    name: "Claude",
    does: "Researches each client and writes the ideal-customer profiles and the emails.",
    where: "console.anthropic.com → Settings → API keys → Create key",
    required: true,
  },
  {
    id: "APOLLO_API_KEY",
    name: "Apollo",
    does: "Finds the people to contact, and their work emails.",
    where: "app.apollo.io → Settings → Integrations → API → Create new key (make it a master key)",
    required: true,
  },
  {
    id: "INSTANTLY_API_KEY",
    name: "Instantly",
    does: "Checks the emails are real and sends the campaigns. Each client usually has their own Instantly workspace, so add one key per client below.",
    where: "app.instantly.ai → Settings → Integrations → API keys → Create API key (API v2, scope all)",
    required: true,
  },
  {
    id: "TREG_API_KEY",
    name: "Treg",
    does: "Finds the emails Apollo misses, cheapest source first, keeping the average under your limit below.",
    where: "treg.to → your account → API token",
    required: false,
  },
];
