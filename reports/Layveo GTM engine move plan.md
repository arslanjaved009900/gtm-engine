# Plan: moving the GTM Engine onto Layveo

Goal: sell the GTM Engine as the Layveo product. Customers sign up at app.layveo.com, describe their business, buy credits, and the agent team (strategist, list builder, copywriter, operator, and the rest) runs outbound for them. Today's Layveo product, the lead-search spreadsheet, is replaced.

## Where things stand today

| | Today |
|---|---|
| Layveo app | The same codebase as app.yurocket.com, chosen by domain. Separate Vercel project, **separate Supabase project** (its own users and database). Sells the "spreadsheet for GTM data", home `/leads`. |
| Layveo billing | Stripe checkout and webhook already work: plans (launch $99, growth $399), credit packs, and a credit balance per **workspace** (`credit_accounts`, `credit_transactions`). The landing page shows different prices ($149/$349) than the code charges. |
| GTM Engine | Lives only in the **YuRocket** Supabase project (`gtm_engine` schema). Admin-only (`isPlatformAdmin`). Data is keyed by a **client slug**, with no link to a workspace or user. Jobs run in GitHub Actions through a worker Edge Function in the YuRocket project. |
| New rate card | Charges each engine cost to the client slug's own ledger (`gtm_engine.credit_ledger`), separate from Layveo's workspace credits. |

So there are three gaps: the engine's data is in the wrong database, nothing ties a client to a customer account, and there are two credit systems.

## Recommended design

1. **Run the engine on Layveo's own database.** Apply the `gtm_engine` migrations to the Layveo Supabase project, and deploy a second worker Edge Function there. The engine's GitHub Actions runner serves both projects: YuRocket for your agency clients, Layveo for customers. Customer data stays fully separate from the agency's. *Alternative:* point Layveo at the YuRocket database. That is faster, but it mixes customer and agency data and breaks Layveo's isolation, so I don't recommend it.
2. **One customer = one workspace; one workspace can run several brands.** Add `gtm_engine.clients (slug, workspace_id, name)`. Every engine page and action checks that the client belongs to the signed-in user's workspace. Agencies on Layveo can add several brands under one workspace.
3. **One credit system, the workspace's.** The rate card stays as built (markup per AI model and data action, with effective dates). The charge trigger debits the workspace's existing `credit_transactions`, so Stripe plans and packs top up the same balance. `gtm_engine.credit_ledger` remains for YuRocket's own agency use.
4. **Hard limits that protect your margin:**
   - Runs stop when the balance can't cover the next step.
   - Each workspace has a daily and monthly spend cap. The engine already has limits per client; they come from the workspace's plan.
   - A low-balance warning, plus an optional auto top-up.
5. **Two views of the same engine:**
   - **Customer:** Command center, Overview, Your turn, Pipeline, the campaigns and approvals, and Billing (balance, usage by agent and by campaign, buy credits). Customers never see provider names, costs or markups.
   - **Layveo admin (you):** Pricing (rate card), all workspaces with balance, spend and margin, keys, and the ability to suspend a workspace.
6. **Who provides what:**

| | Phase 1 | Later |
|---|---|---|
| AI (Claude) | Layveo's key, charged through credits | Same |
| Sending (Instantly) | **Customer's own Instantly account** (they connect a key). Each customer's domains and reputation stay theirs. | Layveo-managed sending inboxes as an add-on |
| Lead data | **Customer's own data key** (Apollo/Treg/etc.), or Layveo's data credits **only once a resale licence is signed** (see the research report) | Licensed waterfall: Apollo reseller or DataForB2B, then Icypeas/Enrow and LeadMagic, verified with MillionVerifier |

## Phases

**Phase 1: foundation (about 1 week)**
- Apply the `gtm_engine` schema and the rate card to the Layveo database, add `clients.workspace_id`, and deploy the Layveo worker.
- Make the engine runner serve both projects and tag every job with its project.
- Switch the charge trigger to workspace credits, add the stop-at-zero check before each run, and add caps per workspace.
- Brand routing: Layveo's home becomes the engine (`/engine`), the old Leads pages leave Layveo's allowlist, and the API blocklist is updated. Also fix the gap where blocked APIs can be reached through layveo.com/api.

**Phase 2: customer experience (about 1–2 weeks)**
- Onboarding after signup:
  1. Company website and offer (the intake agent).
  2. Connect Instantly.
  3. Choose a plan or credit pack.
  4. Approve the first plan (the gates already exist).
- A customer-safe version of each engine page, scoped to the workspace with costs hidden.
- A Billing page with balance, usage by agent and by campaign, invoices, and Buy credits (reusing the existing Stripe checkout and portal).
- Team chat and @mentions, per workspace.

**Phase 3: commercial launch (about 1 week)**
- Rewrite the landing page for the agent team: what it does, cartoon agents, the Command center visuals, plans and credit packs. Remove the leads-spreadsheet messaging.
- Make the prices on the site and in Stripe match one source.
- Legal pages: terms, privacy policy, data processing agreement (DPA), acceptable-use rules for cold email (suppression lists, unsubscribe, no sole traders in the UK without consent).
- A support inbox, and an admin view of every workspace with spend and margin.

**Phase 4: licensed data (whenever contracts allow)**
- Sign one licensed list source plus a white-label finder and verifier, add them as providers, and price them on the rate card.
- Register as a data broker where required (California, Texas, Vermont, Oregon), with deletion-request handling.

## Suggested launch pricing (to check against the rate card)

1 credit = $0.01. Plans include credits, and packs top them up. Suggested pairings: Starter $149/mo with 10,000 credits, Pro $349/mo with 40,000 credits, packs at about $15 per 1,000 credits. At a 3× markup on AI and data, a typical campaign costing $8–15 in AI and data uses about 2,400–4,500 credits. The platform fee carries margin above the usage. **Confirm these numbers** with one month of real spend from the Pricing tab before publishing them.

## Risks

- **Data licence:** Layveo can't resell Apollo or Treg data under self-serve terms. Until a licence is signed, customers bring their own data key, or data stays off Layveo credits.
- **Runner capacity:** GitHub Actions runs one job at a time per workflow. With many customers, jobs queue. A queue with parallel workers (or a small worker service) will be needed after the first 10–20 active customers.
- **Deliverability abuse:** a customer sending spam hurts only their own Instantly account (each connects their own), but the guardian's limits and an acceptable-use policy are still needed.
- **Two databases to migrate:** every future engine migration has to be applied to both projects. Add a script that runs each migration on both.

## Decisions needed from you

1. Separate Layveo database for the engine (recommended), or shared with YuRocket?
2. Remove the old Leads spreadsheet from Layveo entirely, or keep it as a secondary tab?
3. At launch, customers bring their own Instantly and data keys (recommended), or do we wait for data licences?
4. Launch plans and prices: use the suggestion above, or your own?
