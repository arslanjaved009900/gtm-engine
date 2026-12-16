# Email/Phone Finders, Waterfall Enrichment and Email Verifiers for White-Label Resale (Layveo)

Research date: 2026-12-16. Method note: the session's network sandbox blocked direct page fetches of vendor sites (prospeo.io, leadmagic.io, millionverifier.com, coldiq.com, dropcontact.com all failed DNS). All facts below come from web-search result summaries (search engine excerpts of vendor and third-party pages). Wherever only a third-party summary was available, it is labelled "third-party". Before contracting, every price and ToS clause needs to be re-checked on the vendor's own page. To allow direct verification next time, those domains have to be allowed in the session's network settings.

## 1. What each provider does (capabilities)

### Takeaway
The market splits into single-source finders (Prospeo, LeadMagic, Icypeas, Enrow, FindyMail, Hunter, Dropcontact), LinkedIn/phone-centric tools (Wiza, Kaspr, ContactOut), waterfall aggregators (BetterContact) and pure verifiers (MillionVerifier, ZeroBounce, NeverBounce, Bouncer, Reoon, Emailable). For an API-first resale product, the single-source finders with success-only billing plus a cheap bulk verifier are the building blocks.

### Cited Findings
- Prospeo: verified email = 1 credit; mobile = 10 credits (email included), or 9 if the email was already revealed (third-party) — [FullEnrich: Prospeo pricing](https://fullenrich.com/content/prospeo-pricing); [Emelia](https://emelia.io/hub/prospeo-pricing)
- LeadMagic: Email Finder 1 credit per valid email (miss is free), validation 0.25 credit, mobile finder 5 credits (third-party) — [Satellyte LeadMagic review 2026](https://satellyte.ai/blog/leadmagic-review-2026)
- Icypeas: credits shared across all features; email finder 1 credit per found email; email verifier 0.1 credit per check (vendor pricing page, per search excerpt) — [Icypeas pricing](https://www.icypeas.com/pricing)
- Enrow: email finder; bills 0.25 credit for a LinkedIn-URL search that finds nothing, so misses are not always free (third-party) — [ColdIQ email enrichment APIs](https://coldiq.com/blog/best-email-enrichment-apis)
- FindyMail: emails 1 credit, phones 10 credits; finder misses not billed, but every verification call costs a credit (third-party) — [Reply.io email finder APIs](https://reply.io/blog/best-email-finder-apis/)
- Hunter.io: finder 1 credit per email found, verification 0.5 credit, no charge on misses, no phone data (third-party) — [Reply.io](https://reply.io/blog/best-email-finder-apis/)
- BetterContact: waterfall over 20+ data sources, charges only for valid results; phone around 25 credits (third-party) — [BetterContact site](https://bettercontact.rocks/); [Salesrobot review](https://www.salesrobot.co/blogs/bettercontact-review)
- Wiza, Kaspr, ContactOut: LinkedIn-centric email + phone tools; Kaspr advertises unlimited emails under fair use with phone credits sold separately; Wiza and ContactOut gate API to higher plans (third-party) — [Reply.io enrichment APIs](https://reply.io/blog/best-email-enrichment-apis/)
- Dropcontact: REST API with batch enrichment endpoints and async processing for large jobs, available on all plans (third-party) — [SaaSTracker](https://saastracker.org/products/dropcontact)
- Catch-all handling: ZeroBounce marks catch-all results as resolved; Bouncer resolves some catch-alls; NeverBounce mostly just flags catch-alls (third-party) — [Reoon blog (vendor-authored comparison)](https://www.reoon.com/blog/email-verification-pricing/); [OrbiSearch](https://orbisearch.com/blog/best-email-verification-tool)

### Inferences
- Phone finding is 5-25x the credit cost of an email across vendors (LeadMagic 5, Prospeo/FindyMail 10, BetterContact ~25), so Layveo should price phone credits separately, not as one "lookup" unit.
- LinkedIn-URL input is supported by most finders; name+domain input is the universal input. Design the API wrapper to accept both and route accordingly.

### Gaps
- Exact input modes (name+domain vs LinkedIn URL) per vendor not verified on API docs for Enrow, Icypeas, Dropcontact.
- No verified data on Emailable's or Reoon's catch-all verdict logic beyond the snippets above.

## 2. Unit pricing, success-only billing, credit expiry, cost per found email / verification

### Takeaway
Cheapest finders land around $0.017-0.026 per found email at entry tiers (Enrow, Icypeas, LeadMagic, Prospeo), falling under $0.01 at high LeadMagic tiers; verification ranges from about $0.0005/email (MillionVerifier at 1M) to about $0.0035/email (ZeroBounce at 100k). Many published figures conflict across third-party sources.

### Cited Findings
Finders:
- Prospeo: Starter $49 / 2,000 credits, Growth $99 / 5,000, Pro $249 / 15,000, per user per month; 25% off yearly; credits reset at renewal and add-ons never roll over; add-ons from 500 credits for $10 ($0.02/credit). An older source lists $39 Basic / 1,000 credits (likely outdated) (third-party) — [FullEnrich](https://fullenrich.com/content/prospeo-pricing); [LeadMagic blog on Prospeo pricing](https://leadmagic.io/blog/prospeo-pricing); [Outpace newsletter](https://buttondown.com/outpacegtm/archive/prospeo-in-5-minutes/)
- Prospeo Pro: API up to 500,000 enrichments a day (third-party) — [Emelia](https://emelia.io/hub/prospeo-pricing)
- LeadMagic: sources conflict: 24,000 credits for $49.99/mo vs Essential $99 / 5,000 credits and Ultimate $849 / 100,000 credits ($0.0085/credit) (third-party) — [Satellyte](https://satellyte.ai/blog/leadmagic-review-2026)
- Icypeas: Basic $19/month for 1,000 credits; credits never expire; 50 free signup credits (vendor page per search excerpt) — [Icypeas pricing](https://www.icypeas.com/pricing)
- Enrow: entry quoted as EUR 15 per 1,000 credits or $17/mo per 1,000 credits (third-party, conflicting) — [ColdIQ](https://coldiq.com/blog/best-email-enrichment-apis)
- Cost per found email at entry tiers: Icypeas $0.019, LeadMagic $0.022, Prospeo $0.026 (Oct 2026 third-party review); another table gives per-1,000-found Icypeas $3.49, LeadMagic $8.49, Enrow $7.94, which conflicts — [search excerpt summarizing Leadocean/Wizleads/simpleverifier comparisons](https://wizleads.io/blog/email-finder-tools/)
- ColdIQ leaderboard: cost per found email Enrow $0.017, Icypeas $0.019, FindyMail $0.020 — [ColdIQ leaderboard](https://coldiq.com/benchmarks/email-leaderboard)
- FindyMail: Starter $99/mo for 5,000 finder credits (about $0.02/email); estimates $0.02-0.05/email (third-party) — [Reply.io](https://reply.io/blog/best-email-finder-apis/)
- Hunter.io: free 50 credits/mo; Starter $49/mo ($34 annually) for 2,000 credits, about $0.017-0.025/credit (third-party) — [Reply.io](https://reply.io/blog/best-email-finder-apis/)
- BetterContact: about $15/mo for 200 credits (about $0.075/email); Pro from about $49/mo; Enterprise from $799/mo; pay only for valid results (third-party) — [Reply.io enrichment APIs](https://reply.io/blog/best-email-enrichment-apis/)
- Wiza: Starter $49/user/mo plus $0.15/email and $0.35/phone; API only on Email+Phone tier (about $166/user/mo annual, $199 monthly) (third-party) — [Reply.io enrichment APIs](https://reply.io/blog/best-email-enrichment-apis/)
- Kaspr: Starter $65/user/mo ($49 yearly); phone credits about EUR 0.20-0.35 each (third-party) — [Reply.io enrichment APIs](https://reply.io/blog/best-email-enrichment-apis/)
- ContactOut: Email $49/mo, Email+Phone $99/mo; API gated to higher plans; sources disagree on charging for misses (third-party) — [Reply.io enrichment APIs](https://reply.io/blog/best-email-enrichment-apis/)
- Dropcontact: pay-on-success model; plan prices conflict (EUR 79/mo for 500 vs 1,000 credits; EUR 24/mo for 1,000 in another) (third-party) — [Emelia Dropcontact pricing](https://emelia.io/hub/dropcontact-pricing); [SyncGTM](https://syncgtm.com/blog/dropcontact-review); [Derrick](https://derrick-app.com/tools/dropcontact-review)

Verifiers:
- MillionVerifier: $37 per 10k (=$0.0037/email); 500k $349 ($0.0007); 1M $549 ($0.00055); another source quotes $449 per 1M; API pricing not separately published (third-party) — [PuzzleInbox MillionVerifier pricing](https://puzzleinbox.com/blog/millionverifier-pricing-guide); [Reoon blog](https://www.reoon.com/blog/email-verification-pricing/)
- Reoon: about $1.19 per 1,000 at 10k ($11.90), $1.16 per 1,000 at 100k ($116.40), $0.97 per 1,000 at 1M ($972); unknowns never charged; daily plan from $9/mo (vendor-authored comparison; another source says catch-alls are charged like any verdict) — [Reoon blog](https://www.reoon.com/blog/email-verification-pricing/)
- ZeroBounce: about $0.0035/email at 100k (~$350/100k); another source $449 per 100k monthly plan; PAYG from $39 per 2,000; 10,000 for $129 (third-party, conflicting) — [Tomba](https://tomba.io/blog/email-verification-api-pricing); [Reply.io verification APIs](https://reply.io/blog/best-email-verification-apis/)
- NeverBounce: $159 per 100k on a monthly plan (third-party) — [Reply.io verification APIs](https://reply.io/blog/best-email-verification-apis/)
- Bouncer: $400 per 100k (one source); $0.002/email above 500k (another); $0.008/request standard API (another) (third-party, conflicting) — [AuthenCIO](https://www.authencio.com/blog/bouncer-pricing-cheapest-high-volume-verification); [Reply.io](https://reply.io/blog/best-email-verification-apis/)
- Emailable: no reliable price found; one source says Emailable refunds unknowns — [OrbiSearch](https://orbisearch.com/blog/best-email-verification-tool)
- Real-time API verification costs 1.5-2x the bulk rate (third-party) — [Tomba](https://tomba.io/blog/email-verification-api-pricing)

### Inferences
- Cheapest verifier per 100k: Reoon (~$116) < NeverBounce (~$159) < Bouncer/ZeroBounce (~$350-450); at 500k-1M MillionVerifier (~$0.0005-0.0007/email) is cheapest.
- Icypeas' own verifier (0.1 credit, about $0.0019 at the $19 tier) is a cheap in-stack option.
- Credit expiry risk: Prospeo resets at renewal; Icypeas never expires. For a reseller with spiky demand, non-expiring credits matter.

### Gaps
- Official vendor pricing pages could not be loaded; all numbers need re-confirmation. Enterprise/volume API pricing (100k+/month) for Prospeo, Enrow, FindyMail is unpublished.
- NeverBounce, Emailable, Reoon API-vs-bulk differences not confirmed.

## 3. Independent accuracy, bounce and find-rate benchmarks (2025-2026)

### Takeaway
There is no neutral, all-vendor benchmark; nearly all tests are vendor-run. Directionally, Enrow and FindyMail lead on coverage-to-deliverability, Icypeas posts consistently low bounce rates, and LeadMagic/Prospeo results vary by test.

### Cited Findings
- Dropcontact 2025 study (20,000 contacts, 15 tools; Dropcontact funded and topped it): effective enrichment / hard bounce: Icypeas 31.6% / 1.0%; Enrow 40.9% / 2.3%; FindyMail 39.9% / 1.1% — [Dropcontact comparison](https://www.dropcontact.com/the-best-email-finder), as summarized in [Prospeo comparison](https://prospeo.io/s/email-finder-comparison)
- Anymail Finder Sept 2025 benchmark (5,000 contacts; vendor-run): FindyMail 75.1% verified rate; Icypeas 0.5% false-positive rate; Anymail Finder 86.4% vs 49.0% clean emails — [Anymail Finder benchmark](https://anymailfinder.com/email-finder-benchmark)
- Icypeas benchmark (vendor-run): Icypeas and Enrow tied at 1.33% bounce vs 6% market average — [Icypeas benchmark](https://icypeas.com/product/benchmark-email-finders)
- Clay test (confidence scores, not verified accuracy): Icypeas 97.46%, LeadMagic 96.81%, FindyMail 96.33% — [Clay](https://www.clay.com/blog/work-emails-by-segment)
- Prospeo pages report LeadMagic at 53% find rate / 63.5% accuracy in a financial-services CEO test; Prospeo claims 98% accuracy for itself (vendor claims) — [Prospeo email finder API](https://prospeo.io/s/email-finder-api)
- LeadMagic warns sustained find rates below 10% can lead to throttling or suspension (third-party) — [Satellyte](https://satellyte.ai/blog/leadmagic-review-2026)

### Inferences
- Bounce rates of 1-2.3% from top finders still justify a separate verification pass before sending, especially for catch-all domains.
- Layveo should run its own 1-2k-contact bake-off on its ICP before fixing the waterfall order.

### Gaps
- No independent benchmark found for Wiza, Kaspr, ContactOut, BetterContact or the verifiers' accuracy (catch-all resolution) in 2025-2026.

## 4. API availability, rate limits, bulk/async

### Takeaway
All finders listed offer APIs, though Wiza/ContactOut/Kaspr gate them behind expensive plans. Published rate limits are sparse.

### Cited Findings
- LeadMagic: 600 requests/minute, burst about 10/second (third-party) — [Satellyte](https://satellyte.ai/blog/leadmagic-review-2026)
- Prospeo: API on Starter and up; free plan limited/no API; Pro up to 500,000 enrichments a day (third-party) — [Emelia](https://emelia.io/hub/prospeo-pricing)
- Dropcontact: batch endpoints with async processing on all plans (third-party) — [SaaSTracker](https://saastracker.org/products/dropcontact)
- Wiza API only on Email+Phone tier; ContactOut API gated to higher plans (third-party) — [Reply.io](https://reply.io/blog/best-email-enrichment-apis/)
- MillionVerifier API pricing not published (contact sales) (third-party) — [PuzzleInbox](https://puzzleinbox.com/blog/millionverifier-pricing-guide)

### Inferences
- A queue-based job runner with per-vendor rate limiters is needed; LeadMagic's 600 rpm suffices for 100k/month easily.

### Gaps
- Rate limits for Icypeas, Enrow, FindyMail, Hunter, Bouncer, ZeroBounce, Reoon not found.

## 5. Resale / white-label terms and partner programs

### Takeaway
Explicit white-label/resale permission was found only for BetterContact (contract-led API white-label), MillionVerifier (white-label resale allowed, standard credit prices), Bouncer (agency resale at 50% credit discount; white-label limited to reports) and ZeroBounce (Email Finder API in third-party products needs prior approval). Hunter.io explicitly prohibits reselling its data without written authorization. No resale terms were found for Prospeo, LeadMagic, Icypeas, Enrow, FindyMail, Wiza, Kaspr, ContactOut, Dropcontact, Reoon, NeverBounce or Emailable; written permission must be obtained before launch.

### Cited Findings
- BetterContact partner page: "Can we white-label the API? Yes, for contract-led partnerships. Your customers will never see the BetterContact brand." Also offers co-branded compliance pass-through (GDPR, DPA); agency page lists white-label workflows on request at its 20,000+ tier — [BetterContact tech partners](https://bettercontact.rocks/partners-tech/); [BetterContact agencies](https://bettercontact.rocks/agency/)
- MillionVerifier: welcomes customers who offer email verification "as a white label service"; resellers get credits at the same price as regular users, with no promotional offers — [MillionVerifier resellers help page](https://help.millionverifier.com/millionverifier/resellers)
- Bouncer agency partner program: up to 40% recurring revenue share or resell with 50% credit discount; white-label reportedly limited to client reports (third-party for the white-label limit); partner-program customers are deemed Bouncer's customers — [Bouncer agency program](https://www.usebouncer.com/bouncer-agency-partner-program/); [Bouncer partner terms](https://www.usebouncer.com/partner-program-terms-and-conditions/)
- ZeroBounce Email Finder API docs: external use inside a third-party product requires prior approval, a minimum commitment, and compliance with branding/data-handling requirements; reseller inquiries go to partners team — [ZeroBounce Email Finder API docs](https://www.zerobounce.net/docs/email-finder-api)
- Hunter.io content policy: sharing or reselling Hunter data to third parties without prior written authorization is prohibited — [Hunter content policy](https://hunter.io/transparency/content-policy)
- Third-party review: ContactOut, Hunter, RocketReach, Skrapp, FindyMail, Anymailfinder do not publish white-label terms; true white-label resale is rare in this category; Snov.io has a tiered reseller program — [Mailsfinder agency review](https://mailsfinder.com/blog/email-finder-for-lead-gen-agencies)
- Gamalogic offers a white-label program for Email Validation and Email Finder APIs with usage-based reseller tiers (unpublished terms) — [Gamalogic white label](https://gamalogic.com/white-label/)

### Inferences
- Because BetterContact aggregates other vendors (reportedly including Hunter), reselling BetterContact output could still inherit upstream restrictions; get the indemnity/permission in the BetterContact contract.
- Lowest-risk resale stack today: BetterContact (contracted white-label) or direct finder contracts with written resale addenda, plus MillionVerifier for verification.

### Gaps
- ToS text for Prospeo, LeadMagic, Icypeas, Enrow, FindyMail, Dropcontact, Reoon, NeverBounce, Emailable could not be retrieved (fetch blocked). Their resale stance is unknown, not "allowed".

## 6. GDPR stance

### Takeaway
Dropcontact is the clearest GDPR story (no stored contact database, recompute per request, CNIL inspection closed without sanction); BetterContact offers a DPA pass-through. Icypeas' data practices were not verified.

### Cited Findings
- Dropcontact stores no contact database and recomputes data per request from public sources and algorithms (vendor claim, unauditable by reviewers); a 2019 CNIL inspection reportedly closed in November 2020 without sanction — [EuropeanStack](https://europeanstack.com/software/dropcontact); [Derrick](https://derrick-app.com/tools/dropcontact-review)
- Dropcontact reportedly offers EU data hosting / EU-only processing (unconfirmed) — [SyncGTM](https://syncgtm.com/blog/dropcontact-review)
- BetterContact offers a co-branded compliance pass-through (GDPR, DPA) for partners — [BetterContact tech partners](https://bettercontact.rocks/partners-tech/)

### Inferences
- For EU customers, route EU contacts first through Dropcontact (or Icypeas, if its EU practices are confirmed) and sign DPAs with every sub-processor; Layveo becomes a controller/processor chain and must list sub-processors.

### Gaps
- Icypeas, Enrow, LeadMagic, Prospeo DPA and data-retention terms not found.

## 7. Proposed waterfall and blended cost per verified email

### Takeaway
Suggested order: Enrow or Icypeas (cheapest, success-billed) -> LeadMagic (cheap, high limits) -> Prospeo or FindyMail (higher coverage) -> verify all found emails with MillionVerifier (bulk) or Reoon (100k-scale), sending catch-alls to a catch-all-resolving verifier only when needed. Estimated cost: about $0.025-0.035 per verified email at 10k/month and about $0.012-0.02 at 100k/month. These are my estimates from the figures above, not sourced quotes.

### Cited Findings (inputs)
- Finder cost per found email: Enrow $0.017, Icypeas $0.019, FindyMail $0.020 — [ColdIQ leaderboard](https://coldiq.com/benchmarks/email-leaderboard); LeadMagic $0.022, Prospeo $0.026 — [Wizleads](https://wizleads.io/blog/email-finder-tools/)
- LeadMagic Ultimate $849 / 100,000 credits — [Satellyte](https://satellyte.ai/blog/leadmagic-review-2026)
- Effective find rates around 32-41% per single tool in Dropcontact's test — [Dropcontact](https://www.dropcontact.com/the-best-email-finder)
- Verification: MillionVerifier $37/10k, $349/500k; Reoon $116/100k — [PuzzleInbox](https://puzzleinbox.com/blog/millionverifier-pricing-guide); [Reoon](https://www.reoon.com/blog/email-verification-pricing/)
- Enrow bills 0.25 credit on LinkedIn-URL misses — [ColdIQ](https://coldiq.com/blog/best-email-enrichment-apis)

### Inferences (worked estimate, assumptions stated)
Assumptions: 10,000 input contacts; step 1 finds 40%; step 2 finds 20% of the remainder; step 3 finds 15% of what is left; about 7% of found emails fail verification; misses free except Enrow URL misses (0.25 credit).
- 10k/month:
  - Step 1 Enrow: 4,000 found x $0.017 = $68 (+ up to 6,000 x 0.25 x $0.017 = $25 if LinkedIn-URL input) -> ~$68-93
  - Step 2 LeadMagic: 1,200 found x $0.022 = $26
  - Step 3 Prospeo/FindyMail: 720 found x ~$0.023 = $17
  - Total found ~5,920 (59%); finder cost ~$111-136
  - Verify 5,920 with MillionVerifier 10k pack ($37) -> ~$37 (or Icypeas verifier ~$11)
  - ~5,500 verified -> ~$0.027-0.031 per verified email (~$148-173 total)
- 100k/month:
  - LeadMagic at Ultimate tier (~$0.0085/credit) becomes cheaper than Enrow/Icypeas entry tiers, so put LeadMagic first at volume, Enrow/Icypeas second (assume volume discounts reduce them to ~$0.012-0.015).
  - ~59,000 found, finder cost ~$600-900; verification ~59,000 at Reoon ($116/100k scale, ~$70) or MillionVerifier 500k pack pro-rated (~$41)
  - ~55,000 verified -> ~$0.012-0.018 per verified email
- Pricing for resale: at a 2-3x markup, sell credits at roughly $0.06-0.09 per verified email at low volume and $0.03-0.05 at scale; bill customers only on verified results to mirror vendor success billing.
- Phone: price separately (vendor cost ~5-25x an email credit; e.g. LeadMagic 5 credits, Prospeo/FindyMail 10).

### Gaps
- Waterfall step find rates are assumptions; real incremental rates by vendor in sequence are unpublished and must be measured on Layveo's own ICP.
- Volume discounts for Enrow/Icypeas/Prospeo at 100k+ are unpublished.
