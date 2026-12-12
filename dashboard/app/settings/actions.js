"use server";

import { redirect } from "next/navigation";
import { revalidatePath } from "next/cache";
import { rpc } from "../../lib/gtm";

function back(params) {
  revalidatePath("/settings");
  redirect("/settings?" + new URLSearchParams(params).toString());
}

function clientSuffix(client) {
  const s = (client || "").trim().toUpperCase().replace(/[^A-Z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  return s ? "_" + s : "";
}

export async function saveKey(formData) {
  const service = String(formData.get("service") || "");
  const name = service + clientSuffix(formData.get("client"));
  const value = String(formData.get("value") || "").trim();
  if (!value) back({ error: "Paste the key into the box first.", at: service });
  let error = "";
  try { await rpc("gtm_set_key", { p_name: name, p_value: value }); } catch (e) { error = e.message; }
  back(error ? { error, at: service } : { saved: name, at: service });
}

export async function deleteKey(formData) {
  const name = String(formData.get("name") || "");
  let error = "";
  try { await rpc("gtm_delete_key", { p_name: name }); } catch (e) { error = e.message; }
  back(error ? { error, at: "keys" } : { removed: name, at: "keys" });
}

export async function saveSettings(formData) {
  const fields = ["GTM_TREG_MAX_COST_PER_1000", "GTM_TREG_MAX_PER_LEAD", "GTM_ENRICHERS"];
  try {
    for (const key of fields) {
      const value = String(formData.get(key) || "").trim();
      if (value) await rpc("gtm_set_setting", { p_key: key, p_value: value });
    }
  } catch (e) {
    back({ error: e.message, at: "treg" });
  }
  back({ saved: "settings", at: "treg" });
}
