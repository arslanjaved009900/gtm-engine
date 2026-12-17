# gtm-engine: outbound GTM agents (Phases 1-3)

Agents that take a client from an intake form to a live, deliverability-guarded cold email campaign. Phase 1 writes strategy and copy. Phase 2 builds and qualifies the list, personalizes each email, and launches it in Instantly. People approve at two gates, or the Autopilot does it for them (Phase 3), which also plans campaigns, answers replies and learns from results.

```
intake.yaml + inputs/ + website
        │
 Intake Analyst ──► business brain ──[G1 approve]
 ICP Strategist ──► general ICP ─────[G1 approve]
 brief.yaml ──► ICP Strategist ──► campaign ICP ──[G1 approve]
        │                                   │
 Copywriter ⇄ Copy Critic ──► sequence      │
        │                  [G2 approve]     ▼
        │                     List Builder: Apollo search ─► suppress/dedupe ─► enrich (waterfall, credit cap) ─► verify (Instantly)
        │                                   │
        │                     Qualifier: ICP fit score 0-100
        ▼                                   │
 Account Researcher + Personalizer: one sourced observation per lead, or the safe fallback
        │
 Deliverability Guardian preflight ──► Campaign Operator: Instantly campaign (paused) ──► --activate
        │
 Deliverability Guardian (hourly): throttle at 2% bounce / 0.1% complaints, pause at 3% / 0.3%
```

| Agent | Instructions | Output |
| --- | --- | --- |
| Intake Analyst (+ web researcher) | `gtm/skills/intake_research.md`, `gtm/skills/intake_analyst.md` | `BusinessBrain` |
| ICP Strategist | `gtm/skills/icp_strategist.md` | `GeneralICP`, `CampaignICP` |
| Copywriter | `gtm/skills/copywriter.md` | `Sequence` (2 variants × 3-4 steps) |
| Copy Critic | `gtm/skills/copy_critic.md` + `gtm/checks.py` | `Critique` and a pass/fail verdict |
| List Builder | `gtm/listbuilder.py` (code, no model) | leads: found → enriched → verified |
| Qualifier | `gtm/skills/qualifier.md` + `gtm/agents/qualifier.py` | fit score, qualified or rejected with a reason |
| Account Researcher | `gtm/skills/account_researcher.md` | sourced notes per company (`research/<domain>.md`) |
| Personalizer | `gtm/skills/personalizer.md` + checks in `gtm/agents/researcher.py` | values for the sequence's `{{variables}}` |
| Campaign Operator | `gtm/operator.py` (code) | Instantly campaign + uploaded leads |
| Deliverability Guardian | `gtm/guardian.py` (code) | ok / throttle / pause / block decisions |
| Campaign Strategist | `gtm/skills/campaign_strategist.md` | `CampaignPlan`: briefs for the next campaigns |
| Autopilot Reviewer | `gtm/skills/autopilot_reviewer.md` + code checks | approve or redo, in place of a person |
| Reply Handler | `gtm/skills/reply_handler.md` | category, answer, stop/suppress per reply |
| Performance Analyst | `gtm/skills/performance_analyst.md` | `PerformanceReport`: verdicts and learnings |
| Autopilot | `gtm/autopilot.py` (code) | runs everything above, hourly |

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

Credentials: the easiest place to add them is the private **Settings → GTM Engine** page in the
Layveo admin panel (`https://app.layveo.com/admin/keys`, named admins only). Keys saved there
are stored encrypted in Supabase Vault. When running the CLI by hand, set them as environment variables:

- Claude: on your own machine, `ant auth login` (Claude Console sign-in), or set `ANTHROPIC_API_KEY`.
- `APOLLO_API_KEY`: list search and enrichment.
- `INSTANTLY_API_KEY`: verification and sending. Each client has its own Instantly workspace, so set `INSTANTLY_API_KEY_<CLIENT>` per client (for client `northwind`: `INSTANTLY_API_KEY_NORTHWIND`). The same per-client override works for Apollo.
- Optional `TREG_API_KEY`: Treg (treg.to) finds the emails Apollo misses, under a cost rule (below). Leave it unset and the waterfall runs on Apollo alone.
- Optional `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`: also write the event log to Supabase. Create the table first with `sql/001_gtm_events.sql`.

Then, before the first list, check the keys and API paths. This only reads and spends no credits:

```bash
gtm doctor northwind
```

The Apollo and Instantly request fields come from each vendor's API spec, but the REST paths couldn't be checked against the live docs when this was built. If `doctor` reports a 404, fix the path in `ENDPOINTS` at the top of `gtm/providers/apollo.py` or `gtm/providers/instantly.py`.

## Running a client through Phase 1

```bash
gtm init northwind --name "Northwind Ledger" --website https://northwind.example
# fill in data/clients/northwind/intake.yaml (25 questions)
# drop call transcripts, case studies, deck notes (.md/.txt) into data/clients/northwind/inputs/
gtm intake northwind                 # researches the website, builds the business brain
gtm show northwind brain             # review; answer its open questions in intake.yaml and re-run if needed
gtm approve northwind brain --by arslan

gtm general-icp northwind
gtm show northwind general_icp
gtm approve northwind general_icp --by arslan

gtm new-campaign northwind "CFOs hiring controllers"
# fill in data/clients/northwind/campaigns/cfos-hiring-controllers/brief.yaml
gtm campaign-icp northwind cfos-hiring-controllers
gtm show northwind campaign_icp --campaign cfos-hiring-controllers
gtm approve northwind campaign_icp --campaign cfos-hiring-controllers --by arslan

gtm write northwind cfos-hiring-controllers      # copywriter ⇄ critic loop
gtm show northwind sequence --campaign cfos-hiring-controllers --out review.md
gtm approve northwind sequence --campaign cfos-hiring-controllers --by arslan

gtm status northwind
```

Add `-v` before the command to log each model call and critic round.

## Running Phase 2: list, research, launch

Fill in the Phase 2 section of the campaign's `brief.yaml` first: `sender_emails` (warmed Instantly inboxes), `max_enrichment_credits`, `min_fit_score`, sending window and timezone.

How campaigns are planned, filled and tested (`gtm/capacity.py`, `gtm/autopilot.py`):

- **Fewer, bigger campaigns.** At most `max_active_campaigns` (default 2). A second campaign is planned only after every running one has a test verdict, and not within `min_days_between_new_campaigns` (7). The Strategist sees the inboxes' real capacity (emails a day, new people a week) and plans slices big enough for weeks of sending.
- **Lead runway.** Each campaign keeps `runway_days` (7) of people ready ahead of what is sent (qualified, researched, or in Instantly not yet contacted), never more than `max_runway_days` (14). Lists and research happen just in time.
- **Refill before replace.** When a campaign's search runs out, the Strategist widens the same campaign (same persona and offer) up to `max_widen_rounds` (2) times before it gives up its place.
- **Controlled A/B tests.** Each campaign runs a champion against one challenger that changes one element. Once every live version has reached `test_sample_per_variant` (250) people, they have had the whole sequence, and `test_reply_wait_days` (3) business days have passed, the Analyst names the winner and the next test; the Copywriter writes it, the Critic and Reviewer check it, and the Operator adds it in Instantly and switches the losers off (`v_disabled`). After `max_test_rounds` (3) with the best positive reply rate under `min_positive_reply_rate` (0.5%), the campaign stops and a new segment is planned.

How the Campaign Operator sends (`gtm/sending.py`):

- **Spacing:** each inbox waits 9 minutes plus up to 6 random minutes between two emails (9-15 minutes), so sending looks like a person at work, not a burst.
- **Sending window:** each lead's location gives its time zone, and the window is the part of the day that falls in working hours (`sending_window`, local time) for the most leads. It is re-planned whenever leads from new places are added. Leads it can't cover (for example US Pacific in a UK and US East campaign) are named in the run report. Set `timing_by_lead_location: false` to send in `sending_timezone` instead.
- **Daily volume:** read from each inbox's real daily limit in Instantly, split fairly between the live campaigns that share the inbox, and never above what the Guardian allows. The window is kept long enough for an inbox's whole day at that spacing. A Guardian slow-down halves what the campaign really sends and stays until a person runs `gtm guardian-reset`.

```bash
gtm build-list northwind cfos-hiring-controllers --limit 200   # needs the campaign ICP approved (G1)
gtm qualify northwind cfos-hiring-controllers
gtm leads northwind cfos-hiring-controllers --out leads.csv     # optional spot check: who got in and why
gtm research northwind cfos-hiring-controllers                  # needs the sequence approved (G2)
gtm launch northwind cfos-hiring-controllers                    # creates the Instantly campaign, paused
gtm launch northwind cfos-hiring-controllers --activate         # after a look in Instantly: start sending
gtm guard northwind cfos-hiring-controllers                     # one check by hand (the hourly workflow below does it for you)
```

**Hourly bounce check.** The `Bounce check` workflow (`.github/workflows/guard.yml`, `gtm/guard_jobs.py`) runs the Guardian every hour on each launched, unpaused campaign of the clients listed in the `GTM_GUARD_CLIENTS` repository variable (Settings → Secrets and variables → Actions → Variables, comma-separated, e.g. `yurocket-b2b,northwind`). It reads and saves the campaign files on the GTM Engine page, so it only sees campaigns whose `launch.json` is stored there. A pause or slowdown shows as a warning on the run; a failed check fails the run, and GitHub emails the repository owner. Like every workflow that loads keys from the page, it only works from the `main` branch.

Every step is safe to re-run. `build-list` continues from the next search page and stops at the brief's credit cap. `launch` never creates a second campaign; it only uploads leads not yet uploaded. To ship new copy, approve a new sequence and launch it as a new campaign.

**What protects the client's domains:**

- **Only verified emails are sent.** Every address is checked with Instantly verification. Invalid, risky and unknown addresses are dropped. Catch-alls are dropped unless the brief allows them, and even then the launch is blocked if catch-alls are more than 10% of the list. Apollo emails Apollo itself only guesses are never used.
- **Suppression and dedupe.** The client's existing customers, partners and competitors (`excluded_domains` in the general ICP), the client's own domain, `data/clients/suppression.txt` (all clients) and `data/clients/<client>/suppression.txt` (emails or domains, one per line) are never contacted. Each person is in at most one campaign per client. At most 2 contacts per company per campaign. Instantly also skips anyone already in the workspace or on its blocklist.
- **Hard caps in code** (`Caps` in `gtm/config.py`): 30 emails per inbox per day, inboxes need a warmup score of 85 or more, and no open or link tracking. After 50 sends, the Guardian halves the daily limit at a 2% bounce rate or 0.1% complaint rate, and pauses the campaign at 3% or 0.3%. A paused campaign's ceiling stays at 0 until a person runs `gtm guardian-reset ... --limit N --by <name>`. Caps can be tightened through the environment, never loosened past the absolute limits.
- **Personalization can't invent facts.** The researcher must cite a URL for each fact, and business facts only. The personalizer may only use those notes. Code rejects values that are long, contain links, placeholders, exclamation marks, flattery or banned phrases, or have no source, and uses the copy's fallback line instead.
- **Credits are capped.** Enrichment stops at `max_enrichment_credits`. Search is done first and suppression is applied before any paid lookup.

## Phase 3: Autopilot

Turn it on per client with `autopilot.json` in the client's folder (the GTM Engine page writes it):

```json
{"enabled": true, "sender_emails": ["arslan@getyurocket.com"], "reply_mode": "draft",
 "max_active_campaigns": 2, "leads_per_campaign": 300, "auto_activate": true}
```

Every run (the app queues one per enabled client every hour, and right after a person acts on the page) does:

1. **Replies.** The Reply Handler classifies each new reply. Unsubscribes and clear no's go to the client's `suppression.txt` (unsubscribes also to the Instantly blocklist). Interest is marked in Instantly. Answers are sent when `reply_mode` is `send` and the agent is sure; otherwise they are saved as drafts in `campaigns/<c>/replies.jsonl` for a person. Hostile, legal, pricing and unclear replies are always drafts.
2. **Guard.** The Deliverability Guardian checks every live campaign, so the bounce check runs even without `GTM_GUARD_CLIENTS`.
3. **Analyze.** Once a day, the Performance Analyst judges each live campaign (`scale`, `iterate_copy`, `retarget`, `stop`, `too_early`) and keeps the learnings. A `stop` campaign gets no new leads; learnings feed the next plan.
4. **Plan.** The Campaign Strategist writes briefs until the client has `max_active_campaigns` running, never overlapping existing ones.
5. **Advance.** Each campaign moves on: campaign target, review, emails, review, list, qualify, research, launch, activate. The Autopilot Reviewer approves only when the code checks pass (proof ids exist, scoring sums to 100, the Copy Critic passed) and it is confident (`min_reviewer_confidence`). Otherwise the step is redone with the reasons, up to `max_redos` times, then it waits for a person. Approvals are recorded as `autopilot` in `status.json`.

A run stops at `max_usd_per_run` of Claude spend or `max_minutes_per_run`, and the next run continues. Missing keys or inboxes never fail a run: the campaign waits, and `autopilot/status.json` says what it needs. People read `autopilot/log.md`.

```bash
gtm plan northwind --count 2        # just the Campaign Strategist
gtm autopilot northwind --once      # one full run by hand
```

All Phase 2 limits still apply in code: verified emails only, suppression, credit caps, the Guardian's caps and pauses (only a person lifts a Guardian pause).

## Phase 4: meetings, pipeline, follow-ups and our own sender

All of this is off or harmless by default: a client with no `booking` block and no `GTM_SENDER` runs exactly as in Phase 3.

**Booking meetings.** Add a `booking` block to `autopilot.json`:

```json
{"booking": {"enabled": true, "calendar": "google", "calendar_id": "primary",
             "host_timezone": "America/New_York", "working_hours": "09:00-17:00",
             "meeting_minutes": 30, "max_meetings_per_day": 4}}
```

When a lead is interested, the Reply Handler offers three free times from the client's calendar (spread over different days, inside the lead's own working hours). When the lead picks one, the engine checks the slot is still free and books it with an invite and a Meet or Teams link. Nothing is booked for a reply flagged for a person (hostile, legal, an existing customer), and nothing is ever booked on a time the agent made up: an unknown slot, a slot taken meanwhile, or times written with no calendar connected all become a draft for a person. **Booking happens even when `reply_mode` is `draft`** (the invite goes out; the reply text stays a draft). Calendar keys are environment variables, never files: `GOOGLE_CALENDAR_CLIENT_ID`, `GOOGLE_CALENDAR_CLIENT_SECRET`, `GOOGLE_CALENDAR_REFRESH_TOKEN`, or `MS_CALENDAR_CLIENT_ID`, `MS_CALENDAR_CLIENT_SECRET`, `MS_CALENDAR_REFRESH_TOKEN`, `MS_CALENDAR_TENANT`, `MS_CALENDAR_MAILBOX` (add `_<CLIENT>` to any of them for one client). Offers and meetings are kept in `meetings.json`.

**Setting up booking for a client (pilot).**

1. Create an OAuth client. Google: in Google Cloud, enable the Calendar API, create an OAuth client of type *Desktop app*, and set the consent screen to *In production* (or *Internal* for a Workspace domain; in *Testing* Google expires the refresh token after 7 days). Microsoft: register an app in Entra ID with a *Web* redirect `http://localhost:8765` and the delegated permissions `Calendars.ReadWrite`, `User.Read`, `offline_access`.
2. On your own computer, sign in once with the account whose calendar takes the meetings:

   ```bash
   gtm calendar-connect google --client northwind
   ```

   It prints the three keys to save on the admin keys page (app.layveo.com/admin/keys). Nothing is written to disk.

   The admin keys page only has fields for the `*_API_KEY` keys. Until it has more, add the other keys in Supabase (Layveo project → **Integrations → Vault → Add new secret**), named `gtm_engine_` + the key name, e.g. `gtm_engine_GOOGLE_CALENDAR_REFRESH_TOKEN_NORTHWIND`. The engine receives Vault secrets with these names (each optionally with a `_<CLIENT>` suffix): `GOOGLE_CALENDAR_CLIENT_ID`, `_CLIENT_SECRET`, `_REFRESH_TOKEN`, the `MS_CALENDAR_*` keys, `GTM_BOOKING`, `GTM_SENDER`, `MAILBOXES`, `GTM_UNSUBSCRIBE_SECRET`, `GTM_UNSUBSCRIBE_URL` (database function `gtmengine_service_secrets`).
3. Turn booking on for that client only, with a key on the same page (or a `booking` block in `autopilot.json`, which wins when present):

   ```
   GTM_BOOKING_NORTHWIND = {"enabled": true, "calendar": "google", "host_timezone": "America/New_York", "working_hours": "09:00-17:00", "meeting_minutes": 30}
   ```

   `working_hours` may cross midnight: a host in Karachi meeting US leads uses e.g. `"18:00-02:00"`. A slot is offered only when it is inside the host's hours and the lead's own `lead_hours` (default 08:30-18:00, weekdays), so check with `gtm calendar-check` that both overlap.

4. Check what the agent would offer: `gtm calendar-check northwind --lead-tz Europe/London` (with the keys in your environment).

The job log masks every key whose name contains `API_KEY`, `SECRET`, `TOKEN`, `PASSWORD` or `MAILBOXES`, and each password, refresh token and access token inside `MAILBOXES`, `MAILBOXES_<CLIENT>` and `SEED_MAILBOXES`.

**After the booking** (`gtm/meetings.py`, every run). Each meeting keeps the thread it was agreed in (`thread` in `meetings.json`). About a day before (20-28 hours ahead) and again when it starts within 4 hours, the lead gets a short reminder in that thread with the time in their own time zone and the meeting link, each once (`reminders_sent`); in draft mode the reminder waits in `replies.jsonl` as a draft (`kind: "reminder"`), and cancelled or held meetings get none. A lead who asks to move the meeting is offered real free times and, when they pick one, the calendar event is moved (`status: "rescheduled"`, `rescheduled_from` kept); a lead who calls it off gets a polite answer, the event is cancelled (`cancelled_by: "lead"`) and the deal goes back to interested. Every run also reads the next 14 days of meetings back from the calendar: deleted there means cancelled (`cancelled_by: "calendar"`), moved there means the new time is kept, and a declined invite means cancelled plus a follow-up offering new times. A calendar error never stops a run.

**Out of office.** When an auto-reply gives a return date (read by the Reply Handler, or by our own sender from the auto-reply), a check-in is queued for the day after in `followups.json`, and with our own sender the lead's next sequence email waits until after it.

**Approving drafts, and the autonomy ladder** (`gtm/approvals.py`). When a person approves a draft in the app (status `approved`, with `approved_text` and `approved_unchanged`), the next run sends it in the lead's thread and marks it `sent` (or `send_failed` with `send_error`). Approvals are counted in `autonomy.json`. After 20 drafts approved without a change, with under 20% of approvals edited, the Reply Handler switches from drafts to sending on its own (`reply_auto_promote`, on by default; written to `autopilot.json`, so a person can switch it back) and Nova tells the client in the chat. Replies the Reply Handler marks sensitive (pricing, legal, hostile, an existing customer, unsure) always wait for a person. Other channels plug in with `register_channel_sender("linkedin", fn)`.

**Weekly report** (`gtm/weekly.py`). Every Monday (or 7 days after the last one) Nova writes `reports/weekly-<date>.md` and `reports/weekly-latest.json`: meetings booked, held and no-shows, replies, spend and cost per meeting, results by campaign, LinkedIn numbers when the channel is used, and highlights. She posts a short summary in the team chat; the app shows and emails the report (`"emailed": false` until it has). The Performance Analyst also judges campaigns on meetings and cost per meeting first, with replies as the earlier signal.

**Pipeline.** Every reply moves the lead's deal in `crm/deals.json` (contacted, replied, interested, nurture, meeting booked, meeting held, qualified, won, lost; forward only). After a meeting ends the engine asks a person once how it went:

```bash
gtm pipeline northwind                                   # deals by stage, next actions due
gtm meeting northwind dana@acme.com held --by arslan      # or no-show / cancelled
```

**Results report.** `gtm report northwind --days 7 --tz America/New_York` writes `reports/results-<date>.md` and `.json`: meetings booked, held and no-shows, replies and positive replies by campaign, meetings coming up, the pipeline, drafts waiting for a person, follow-ups due, and the questions the knowledge centre could not answer. It reads only the client folder, so it needs no keys.

**Follow-ups** (`"follow_ups": true`, the default). A "not now" gets a check-in on the date the lead gave; a no-show gets a reschedule note; a referral ("talk to Sam, sam@acme.com") becomes a new lead, checked against suppression and existing leads and verified at once, so the live campaign picks it up even when its list is full (a stopped campaign hands it to a person). Follow-ups are written by the `follow_up` skill and obey `reply_mode` like replies do. They are kept in `followups.json`.

**Knowledge centre.** Put the client's own documents as `.md` or `.txt` files in `knowledge/` in the client folder: FAQ, pricing rules, security answers, integrations, case studies. For each reply the Reply Handler gets the few most relevant passages (BM25 search, no outside service) next to the business brain, and answers only from those two. A question neither covers becomes a draft for a person and is added once to `knowledge/unanswered.md`; when the client writes the answer into any file there, every later lead gets it. The app's Company knowledge (`knowledge/company.json`: products with their value proposition, pain points and features, customer results, the ideal customer) also goes, in a compact form, to the Copywriter, the Personalizer and the Reply Handler next to the business brain; without it (or when it can't be read) `knowledge/company.md` is used, and without either the prompts are as before.

**Sending engines.** Each client picks one with `GTM_SENDER_<CLIENT>` (or a shared `GTM_SENDER`); the app's Settings → Integrations → Sending engine writes it:

| `GTM_SENDER` | In the app | Needs | What runs where |
|---|---|---|---|
| `native` | Layveo (built-in) | `MAILBOXES_<CLIENT>` | Our own SMTP/IMAP sender below: sequences, replies, bounces, mailbox health, placement tests |
| `instantly` (default) | Instantly | `INSTANTLY_API_KEY_<CLIENT>` | The campaign runs in the client's Instantly workspace (`gtm/providers/instantly.py`) |
| `smartlead` | Smartlead | `SMARTLEAD_API_KEY_<CLIENT>` (or `SMARTLEAD_API_KEY`) | The campaign runs in the client's Smartlead account (`gtm/providers/smartlead.py`) |

All three have the same surface, so the Operator, Guardian, Reply Handler and Analyst work the same way. Email verification still uses Instantly (or Treg) whatever the engine. Check a client's set-up with `gtm senders-check northwind`: it names the engine, tries the key (one read call) or signs every mailbox in to SMTP and IMAP and out again, and prints no secret. `gtm check-keys` also tests `SMARTLEAD_API_KEY*` and `INBOXKIT_API_KEY`.

**Smartlead.** The adapter translates Instantly's campaign shape: sequences (Instantly's delay *after* a step becomes Smartlead's delay *before* the next), the sending window and days, the gap between emails, no open or click tracking, plain text, stop on reply, the campaign's mailboxes (matched by email), and the variables (`{{firstName}}` → `{{first_name}}`, `{{sendingAccountFirstName}}` → `{{sender_first_name}}`, uploaded with each lead). Replies are read from the campaign's statistics and each replying lead's message history and answered in the same thread; interest goes to Smartlead's lead categories; unsubscribes go to its global block list; an out-of-office lead is paused and resumed after the return date. Where Smartlead has no equivalent: the campaign's daily total becomes a cap on *new leads* a day (daily total ÷ number of steps), there is no random extra wait and no unsubscribe-header setting, and spam complaints are not reported (counted as 0). The key is sent as Smartlead's `api_key` query parameter and is scrubbed from errors and HTTP logs. The paths follow Smartlead's API reference but were not tried against the live API from the build sandbox: run `gtm senders-check` with a real key before a pilot.

**Our own sender** ("Layveo built-in", instead of Instantly). Set `GTM_SENDER=native` (or `GTM_SENDER_<CLIENT>=native`) and give the inboxes as JSON in `MAILBOXES` (or `MAILBOXES_<CLIENT>`):

```json
[{"email": "dana@getnorthwind.com", "name": "Dana Reyes", "password": "...",
  "smtp_host": "smtp.gmail.com", "smtp_port": 465, "imap_host": "imap.gmail.com",
  "daily_limit": 25, "warmup_score": 92}]
```

It sends over SMTP and reads replies, bounces and out-of-office mail over IMAP. It keeps the campaign's days and hours in the lead's time zone, the campaign total and each inbox's daily limit, 9 to 15 minutes between emails from one inbox, and one campaign per person. Follow-ups go in the same thread; a reply stops the sequence. `GTM_UNSUBSCRIBE_URL` adds a one-click unsubscribe link (otherwise a mailto), signed with `GTM_UNSUBSCRIBE_SECRET`. Daily limits count the last 24 hours, and the worker and the autopilot take a file lock before changing campaign state. Instantly (or Treg) is still needed to verify emails. Warmup is not included: warm inboxes with a partner first.

**Google Workspace and Microsoft 365 mailboxes (OAuth).** Mailboxes connected with Google or Microsoft sign-in in the app have no password:

```json
[{"email": "dana@getnorthwind.com", "name": "Dana Reyes", "auth": "google_oauth", "refresh_token": "...",
  "daily_limit": 25, "source": "google"},
 {"email": "sam@getnorthwind.com", "auth": "microsoft_oauth", "refresh_token": "...", "source": "microsoft"}]
```

The servers default to `smtp.gmail.com:587` / `imap.gmail.com:993` and `smtp.office365.com:587` / `outlook.office365.com:993`. The engine exchanges the refresh token for an access token with the platform's OAuth apps (`GOOGLE_CALENDAR_CLIENT_ID`/`_SECRET`; `MS_CALENDAR_CLIENT_ID`/`_SECRET`/`_TENANT`, tenant `common` when unset, scopes `SMTP.Send` and `IMAP.AccessAsUser.All`), keeps it in memory only until shortly before it expires, and signs in with XOAUTH2 (SMTP `AUTH XOAUTH2`, IMAP `AUTHENTICATE XOAUTH2`). A refused refresh token counts as a sign-in failure, so three in a row suspend the mailbox ("connect the Google mailbox again"); an unreachable token endpoint or a missing OAuth app does not. Seed inboxes may use OAuth too. A Microsoft refresh token the provider rotates is not written back: the stored one keeps working until it expires unused.

**Layveo Mailboxes (bought through InboxKit).** Mailboxes the client buys in the app arrive in `MAILBOXES_<CLIENT>` as password mailboxes with `"source": "layveo"` and their `inboxkit_uid`, and send like any other. With the platform's `INBOXKIT_API_KEY` and the client's InboxKit workspace in `inboxkit.json` (`{"workspace_uid": ...}`, written by the app), the autopilot's mailbox step (`gtm/inboxkit.py`) reads each one's warmup health score and status from InboxKit at most every 6 hours: the score becomes the mailbox's `warmup_score` in `native/mailboxes.json` (which the Guardian's 85 minimum reads), and a mailbox InboxKit reports suspended, failed, cancelled or deleted is flagged for a person. It only reads, and an InboxKit outage never stops a run.

**Mailbox health.** Each mailbox has a `status` in `native/mailboxes.json`: `active`; `resting` for 72 hours when its own bounce rate reaches the Guardian's halve threshold (2%, judged after 50 sends) or a placement test finds it in spam; `suspended` after 3 sign-in failures in a row (fix the password or reconnect the Google/Microsoft mailbox; it is tried again once a day). Leads waiting for their first email move from a resting mailbox to the others; every pending lead moves off a suspended one. New leads go to the active mailbox with the fewest leads waiting. The autopilot tells a person when fewer than 2 mailboxes are healthy or there is less than 10% spare sending capacity.

**Inbox placement tests.** Save seed inboxes you control (at Gmail, Outlook and others) as `SEED_MAILBOXES`, a JSON list in the same shape as `MAILBOXES`. `gtm placement-test northwind` sends one short, neutral email from each mailbox to every seed with a unique token in the subject; run it again after about 10 minutes (or use `--wait 10`) to look for each one in the inbox and the spam folder (`[Gmail]/Spam`, `Junk Email`, `Junk`, `Spam`). Results go to `native/placement.json`; a mailbox that lands in spam rests. The autopilot runs a test every week and before a campaign's first launch; with no seeds it warns and sending goes ahead.

The native sender keeps its state in the client folder (`native/`), so it needs **one long-running host** where that folder lives, running both the worker and the hourly autopilot:

```bash
gtm send-worker northwind                 # loop: read replies, send what is due, every 60s
gtm send-worker northwind --once          # one pass
```

The hourly GitHub Actions job alone cannot run it, because the worker has to run every minute against the same folder.

## LinkedIn (Unipile)

LinkedIn runs next to the emails, per campaign, through one Unipile workspace for the whole platform.

- **Key:** `UNIPILE_API_KEY` on the admin keys page (Unipile API v2, fixed base `https://api.unipile.com/v2`; no DSN). Without it the run report says so and LinkedIn waits.
- **Accounts:** clients connect one or more LinkedIn accounts on the LinkedIn page of the app (Unipile's hosted sign-in). The app writes `linkedin/accounts.json` with each account's daily limits, time zone, working hours and on/off switch; `gtm linkedin-check <client>` lists them with their Unipile status (names and statuses only).
- **Per campaign:** `campaigns/<c>/channels.json` (written by the app; the Campaign Strategist may propose `email+linkedin` for a new campaign when the client has an account, and writes the file only if it does not exist). Missing file = email only. With LinkedIn on, the Copywriter also writes `linkedin_copy.json` (invitation note up to 300 characters, no links; first message; one follow-up), checked in code like the emails; it is sent only once approved (by a person in the app, or by the autopilot Reviewer on auto when the checks pass and the emails are approved).
- **Sequence:** invitation `invite_after_days` after the first email (as soon as the lead is ready when the campaign is LinkedIn only), first message `message_after_accept_days` after they accept (at once if already connected), one follow-up `followup_after_days` later. Leads without a LinkedIn URL are skipped. Leads are spread over the campaign's accounts and stay on theirs.
- **Limits in code:** at most 25 invitations and 50 messages per account per day (the account's own settings can only lower that), only in its working hours Monday to Friday in its time zone, a share of the day per hourly run with random gaps, and 48 hours of rest whenever LinkedIn pushes back (LinkedIn's invitation limit, `403 provider/usage_limit_reached`, pauses only invitations). Unipile's own rate limiter (`429 api/too_many_requests`) just ends that account's work for the run; a person who handled an invitation in the past 3 weeks (`422`) is skipped. A disconnected account waits for the client to reconnect it.
- **Replies:** LinkedIn messages go through the Reply Handler (`replies.jsonl` rows with `"channel": "linkedin"`), so knowledge answers, booking, the pipeline and follow-ups work as for email. Answers go back in the same chat (send mode) or wait as drafts; drafts approved in the app are sent into the same chat (by the approvals sender, `gtm/approvals.py`, when present; otherwise by the LinkedIn step). A reply on any channel stops the lead's LinkedIn steps, a LinkedIn reply stops its emails, unsubscribes stop everything, and a message the account owner typed by hand stops the lead.
- State: `linkedin/state.json` (accounts: status, today's counts) and `campaigns/<c>/linkedin_state.json` (leads: stage and timestamps). The results report adds `linkedin: {invites, accepted, messages, replies}`.

## Lead source without Apollo

With no Apollo key (or `GTM_PEOPLE_SOURCE=treg`), the List Builder searches people through Treg's routed `treg.people.search` (27 providers, cheapest first; `gtm/providers/treg_search.py`). Each call asks for 25 rows and is capped at `GTM_TREG_SEARCH_MAX_COST` (default $0.50) with `X-Treg-Route-Max-Cost`. It runs one location of the campaign target at a time, and keeps Treg's page cursor in `treg_cursors.json` in the client folder so the next run continues. Emails still come from `treg.people.email.find` under the cost rule below, and are verified before anyone is emailed. Treg spend is recorded per job next to Claude's.

## Treg and the cost rule

Apollo stays the free people search and the first email finder. Leads it can't find an email for go to Treg's `treg.people.email.find`, which tries many data providers, cheapest first, and checks each address in the same call (`X-Treg-Route-Verify: strict`). A `valid` verdict counts as verified, so those leads skip the separate Instantly check.

The rule: **the average Treg cost per 1,000 leads found stays under $10.** Before each lookup, the engine works out how much it may spend:

```
allowance = $10 / 1,000 x (leads found so far + 1) - total spent so far
```

It sends that as `X-Treg-Route-Max-Cost`, a ceiling Treg enforces on its side. A lookup no provider can do within the ceiling is refused with no charge, and the lead waits for the next run.

- At the start, the allowance is 1 cent per lookup, so only the cheapest providers qualify.
- Every lead found for less than 1 cent banks the difference. For example, after 1,000 leads at $5 in total, the next lookup may spend up to $5.01, so pricier providers become usable while the average stays under $10.
- Lookups that find nothing still count against the average.
- No single lookup may cost more than `GTM_TREG_MAX_PER_LEAD` (default $0.25), however much is banked.

| Setting | Default | Meaning |
|---|---|---|
| `GTM_TREG_MAX_COST_PER_1000` | `10` | Average dollars per 1,000 leads found |
| `GTM_TREG_MAX_PER_LEAD` | `0.25` | Most one lookup may cost |
| `GTM_ENRICHERS` | `apollo,treg` | Waterfall order |
| `TREG_API_KEY_<CLIENT>` | none | Per-client key, if clients pay separately |

The ledger lives at `data/clients/treg_ledger.json` and is shared by all clients, because one Treg balance pays for all of them. It also keeps a per-client breakdown. To see spend against the rule:

```bash
gtm treg
```

`gtm doctor` checks the Treg key for free: it asks with a ceiling no provider can meet, and Treg refuses without charging.

## How quality is enforced

- **Claims trace to proof.** The business brain gives every usable proof point an id (P1, P2...). Each email lists its factual claims with the proof id behind them. Unknown ids, unnameable customers and forbidden claims are blocked in code (`gtm/checks.py`), not just by the prompt.
- **No guessing.** Agents write gaps into `open_questions` instead of inventing facts; these show up in `gtm show` for the account lead to resolve with the client.
- **Two layers of review.** The model critic scores relevance, specificity, clarity, CTA and tone (1-5). Code checks length, links in step 1, fake "Re:" subjects, spam and AI-sounding phrases, undefined `{{variables}}` and CTA type. A sequence passes only with no blocking issues and an average of at least 4.0 per email. Otherwise the copywriter revises, up to 2 times, and the result is saved either way with the reasons.
- **Approval is per version.** Saving a new version clears its approval, so nothing downstream runs on an unreviewed edit.

## Model settings

- Every agent uses `claude-opus-5-5` with adaptive thinking (`gtm/config.py`; override the model with `GTM_MODEL`). Strategy and copy agents run at `effort: high`. The per-lead agents (qualifier, account researcher, personalizer) run at `medium` because they run hundreds of times per campaign. Raise them in `Settings.effort` if their output falls short in review.
- Requests opt into server-side refusal fallbacks (`fallbacks: "default"`): if a safety classifier declines a request, the API retries it on a fallback model in the same call. Remove `fallbacks`/`betas` in `gtm/llm.py` to turn this off.
- Website research uses Anthropic's server-side web search and web fetch tools; `gtm intake --no-research` skips it.
- Agent instructions are sent as a cacheable system prompt.

## Storage

Documents are versioned JSON under `data/clients/<client>/` (git-ignored: it holds client data). `status.json` records approvals. Each campaign folder also holds `leads.jsonl` (the working lead list), `list_state.json` (search page and credits spent), `research/`, `guardian.json` (the Guardian's decisions and ceiling) and `launch.json` (the Instantly campaign id).

Every action that touches leads, credits or sending is appended to `data/clients/<client>/events.jsonl`, and to Supabase's `gtm_events` table when configured. A Supabase outage never stops a run.

YuRocket stays the system of record for strategy and copy: after approval, push the brain, ICPs and sequence to the client's YuRocket profile and Copy Studio (from Claude Code via the YuRocket connector). Direct sync is not built yet.

## Tests

```bash
.venv/bin/pytest -q
```

The tests run offline: a fake model and fake vendors drive the full pipeline with its gates, revision loop, credit cap, suppression, verification, qualification, research fallbacks, launch and Guardian decisions. Mocked HTTP transports check the exact requests sent to the Claude API, Apollo, Instantly and Supabase.

## Phase 1 exit criterion

Account leads approve 80% of generated strategy and copy with only light edits. Track it per client: count versions approved as generated vs. edited first.

## Phase 2 exit criterion

One pilot campaign live end to end, with a bounce rate under 2% and no human list work. The `Bounce check` workflow runs the Guardian hourly; read the bounce rate from its output or from the `guardian.check` events.

## Layveo server worker

Layveo's own sending, the agents' jobs and the hourly bounce check run on an always-on Layveo server
(`gtm server-worker`). Install and operate it with [deploy/server/README.md](deploy/server/README.md).
