# Layveo: sale-readiness audit and admin panel plan

16 December 2026. Checked against the live app.layveo.com code (main at #168) and Layveo's database
(read-only).

## Where things stand

- layveo.com shows the GTM Engine landing page; app.layveo.com shows only the GTM Engine and Settings.
- 32 accounts, all free, none paying, 5 active in the last 30 days. No engine brands or runs yet.
- Prices are set: a credit is worth $0.011; AI is charged at 3× cost, lead data at 2×.
- The Claude and lead-data keys are not saved yet, so the agents can't run.

## Audit: what to fix before selling

### Must fix: customers see things that cost you money or reveal suppliers

| # | Problem | Where | Fix |
|---|---|---|---|
| 1 | Customers can add **their own Claude/AI keys** | Settings → AI keys, AI | Hide on Layveo and block those pages and their APIs |
| 2 | Customers see **data supplier names** | Settings → Data vendors, Integrations, Connections | Hide on Layveo; block the APIs |
| 3 | Leftover tabs that mean nothing to a GTM Engine customer | Settings → Upwork mapping, Client data, Agent access, Exclusions, Tags, API keys, AI, Activity | Layveo settings become: Profile, Team members, Billing, Credit usage, Notifications |
| 4 | Top bar shows **"AI $0.00 MTD"**, which is your cost in dollars | Top bar, every page | Hide on Layveo; customers see only their credit balance |
| 5 | Admin pages (Overview with Claude/Treg costs, Clients for all accounts, Pricing, Keys) sit **inside the customer app** | GTM Engine tabs | Move them to the admin panel (below). Customers never had access to them, but the mix is confusing and risky |
| 6 | Older admin tools on Layveo treat **the owner of the oldest workspace** as platform admin when no admin list is set. Today that's you, so nothing has leaked, but it's fragile | /api/admin/credits, /api/admin/platform-keys, Settings → Admin | One admin rule for Layveo: the named admin list only |

### Must fix: promises the product doesn't keep

| # | Problem | Fix |
|---|---|---|
| 7 | The landing page says the free plan includes **300 credits each month**, but free accounts get 300 credits **once**, at signup | Recommended: give free accounts 300 credits each month (a monthly top-up), or change the wording to "300 credits to start" |
| 8 | Paid plans and credit packs have **never been tested end to end** on Layveo (Stripe prices, the webhook, credits arriving) | One real test purchase in test mode, then a refund |
| 9 | When an account runs out of credits, new runs stop, but **reply handling** isn't checked against credits | Stop paid reply work at zero credits; tell the customer |

### Should fix soon

| # | Item |
|---|---|
| 10 | A support email address (e.g. support@layveo.com) on the site, legal pages and emails; Privacy still lists a personal address |
| 11 | Lawyer review of Terms, Privacy, Acceptable Use and Data Processing; add a refund and credit-expiry policy |
| 12 | Emails to customers: welcome, low credits, run finished, campaign paused |
| 13 | Monitoring: an alert when runs fail or the Guardian pauses a campaign |
| 14 | Agents run on a schedule (hourly) on GitHub. Fine for the first dozens of customers; plan a dedicated worker before hundreds |

## The admin panel

### Where it lives

**Recommended:** `app.layveo.com/admin`, open only to admins named in Layveo's database. It's private, needs no
DNS or Vercel changes, and can be built and shipped by me alone. It can move to its own address
(`admin.layveo.com`) later; that needs one DNS record and one Vercel domain.

Customers never see a link to it, and the address returns "not found" for anyone who isn't an admin.

### What it contains

1. **Dashboard:** accounts (total, active this week, paying), money in (plans and packs this month),
   credits sold vs. used, what AI and lead data cost you, and your margin.
2. **Workspaces:** every customer account with owner, plan, credit balance, brands, campaigns, last
   active and status. Search and filter.
   - **Workspace page:** members, plan, credit history, brands and campaigns, runs, what they've spent.
   - **Actions:** add or remove credits (with a reason), change plan, set daily and monthly credit
     caps, pause or resume, turn the engine on or off for them.
3. **Create a workspace by hand:** owner email (they get an invite), plan, starting credits, access.
4. **Pricing:** credit value, AI and lead-data markups with the date each takes effect, plans and packs
   as sold, and a "what a customer pays for X" calculator.
5. **Provider keys:** Claude, lead data (Treg, and later others), Apollo, and the runner token. Saved
   encrypted; only the last four characters show. Customers can't add their own.
6. **Usage and margins:** per workspace and per month, your cost vs. credits charged.
7. **Engine operations:** runs queued, running and failed; campaigns the Guardian paused; retry or
   cancel.
8. **Admin log:** who changed what and when (credits, plans, prices, keys).

### What changes for customers

Their GTM Engine shows only: Get started, Command center, Your turn, Pipeline, Brands and Billing,
in credits, with no supplier names or dollar costs. Settings shows Profile, Team members, Billing,
Credit usage and Notifications.

## Plan

| Phase | What | Who | Size |
|---|---|---|---|
| A | Customer cleanup: audit items 1–7 and 9 | Me | about a day |
| B | Admin panel v1: dashboard, workspaces (list, page, credits, caps, pause), pricing, provider keys; move the engine's admin tabs into it | Me | 1–2 days |
| C | Admin panel v2: create workspaces by hand with an invite, usage and margins, engine operations, admin log | Me | 1–2 days |
| D | Test purchase (8); support email (10); lawyer review (11) | You, with my steps | — |
| E | Customer emails (12), monitoring (13) | Me | about a day |

Ready to sell after A, B and D. C and E can follow in the first weeks.
