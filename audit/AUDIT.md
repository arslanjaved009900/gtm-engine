# GTM Engine audit (14 Dec 2026)

## What it is
A Python engine (`gtm/`) that takes a client from an intake form to a live cold-email campaign, plus a small Next.js control panel (`dashboard/`) for API keys and the Treg spending rule.

## How it works
1. **Intake.** The Intake Analyst reads `intake.yaml`, the files in `inputs/` and the client's website (Claude web search), then writes the **business brain**. A person approves it (gate G1).
2. **ICP.** The ICP Strategist writes a **general ICP** and a **campaign ICP** for each campaign brief. Each needs approval (G1).
3. **Copy.** The Copywriter and Copy Critic loop up to 3 rounds. Checks in code (`gtm/checks.py`) block links in step 1, banned or spammy phrases, unknown proof ids and undefined variables. A person approves the **sequence** (G2).
4. **List.** Apollo search (free), then suppression and dedupe, then enrichment (Apollo, then Treg under the $/1,000 rule), then Instantly verification. Only verified emails continue.
5. **Qualify and personalize.** The Qualifier gives each lead a 0-100 fit score. The Researcher must cite a URL for each fact. The Personalizer fills the variables, and code rejects risky values.
6. **Launch.** The Guardian preflight checks inbox warmup (85 or more), catch-all share and caps. The Operator creates the Instantly campaign paused, uploads leads, and activates only with `--activate`.
7. **Guard.** Run hourly. It halves the daily limit at 2% bounces or 0.1% complaints, and pauses at 3% or 0.3%. Only a person can raise the limit again.

**Where it runs.** Steps 1-3 run from the YuRocket page queue through GitHub Actions (`run-jobs.yml` and `gtm/jobs.py`). Keys reach the job through GitHub OIDC and a Supabase edge function, so no secrets are stored in GitHub. Steps 4-7 are **CLI only** for now.

## Verified here
- `pytest`: **68/68 pass**.
- The dashboard builds and runs (Next 16, React 19). It ran against a mock of the Supabase functions that uses the same validation as `sql/002_dashboard_keys.sql`.
- Settings tested in a real browser: save key ✓, malformed key rejected ✓, Treg rule saved and reloaded ✓, remove key ✓, password lock (401 without password) ✓, no console errors.

## Findings (most important first)
1. **The Guardian isn't scheduled.** *(Fixed 15 Dec: `.github/workflows/guard.yml` runs it hourly for the clients in the `GTM_GUARD_CLIENTS` repository variable.)* The README says to run `gtm guard` hourly, but no workflow does it. Once a campaign is live, nothing automatically throttles or pauses on bounces unless someone runs it. Add a cron workflow, or add `guard` to the job runner.
2. **Phase 2 isn't wired to the page or the job runner.** build-list, qualify, research and launch only run from a local CLI with local `data/`. If they move to `gtm/jobs.py` as is, `treg_ledger.json` and the list state would sit in a temporary folder and be lost. The ledger lives outside the client folder, and only the client folder is pushed back.
3. **Vendor API paths are unverified** (README note). Run `gtm doctor <client>` with real keys before the pilot.
4. **The home page "required keys" check counts per-client keys as global.** A Claude key saved only for `northwind` makes the home page say Claude is set, but other clients would fail. This is fine for Instantly, which is per client, but misleading for Claude and Apollo.
5. **"Remove" deletes a key immediately, with no confirmation.**
6. **Deliverability caps can't be changed from Settings.** `GTM_MAX_DAILY_PER_INBOX` and `GTM_MIN_WARMUP_SCORE` can only be set as environment variables. The SQL whitelist allows only the 3 Treg settings. (This may be deliberate.)
7. **The Claude cost shown on the page uses prices hardcoded in `gtm/llm.py`**, so it's only an estimate.
8. **The live settings page is in the YuRocket app** (`app.yurocket.com/settings/gtm-engine`), which isn't in this repo, and neither is the `gtm-engine-worker` edge function. This audit covers `dashboard/`, the standalone version, and the engine side of the job queue.

## Live check, 15 Dec 2026 (client `yurocket-b2b`)
Checked against the GitHub Actions runs and the `gtm_engine` tables in the shared Supabase project (read-only).

**Working:** one job ran end to end. On 13 Dec, `intake` built business profile v1 (Claude cost $0.42) and saved it back to the page with its readable copy, the website research and `status.json`.

**Current state:** the profile is **waiting for your approval** (`approved: false`). Nothing else is queued, so the pipeline is idle until it's approved and the next step is queued.

Issues:
1. **The job waited about 17 hours to run.** It was queued 13 Dec 00:50 and started at 17:40. The page didn't start the workflow (no GitHub token saved there), and GitHub ran the 3-hourly schedule only about once a day (runs on 13, 14 and 15 Dec only). Fix: save a GitHub token on the page so it starts the run immediately.
2. **The Apollo key is missing.** List building can't run without it.
3. **The key checks are out of date.** They tested `*_YUROCKET` keys that were later re-saved as all-client keys, and "Check API keys" has not run since. Re-run that workflow after adding Apollo.
4. **The intake is thin**, so the profile has 17 open questions. Empty: sender name, title and background, booking link, tone, competitors, objections, guardrails; `inputs/notes.md` is blank. The copy steps will have little to work with until these are filled in.
5. **Possible typo in the only proof point:** "Stringer Sports". The YuRocket connectors list a client named "Stinger Sports". Confirm the name before any email uses it.
6. **A leftover client `yurocket`** exists with an almost empty intake (name and website only). Delete it, or use it instead of `yurocket-b2b`.
