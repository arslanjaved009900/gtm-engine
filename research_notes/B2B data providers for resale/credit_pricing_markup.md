# Credit Pricing & Markup Models for a White-Labeled GTM Engine (Layveo)

Research date: 2026-12-16. All prices USD. Several vendor sites (clay.com, metronome.com, withorb.com, help.instantly.ai) were unreachable from the research sandbox, so some figures below come from search-result summaries of those pages and third-party guides; these are flagged. Verify on vendor pages before publishing prices.

## How do Clay, Apollo, Instantly, Amplemarket, Smartlead, Lemlist, Lusha, Seamless.AI price credits, and what markup over wholesale do they appear to take?

### Takeaway
The market has converged on prepaid credit buckets bundled into tiered subscriptions, with data-type-weighted credit costs (email ~1 credit, mobile ~8-10 credits), partial or no rollover, and paid top-ups. Clay (March 2026) moved to a two-meter model, separating marked-up third-party "Data Credits" from platform "Actions", and allows bring-your-own API keys. Implied resale prices are about $0.03-0.07 per credit/lead, versus wholesale verified-email costs of about $0.01-0.02. That is roughly a 2x-5x markup on data.

### Cited Findings
**Clay**
- On March 11, 2026, Clay split its single credit into two meters: **Data Credits**, which cover data and AI bought from marketplace vendors at 0.5-10+ credits depending on data type, and **Actions**, which cover platform work at 1 action per enrichment. Data Credits roll over up to 2x the monthly limit. Actions do not roll over and cannot be topped up. Plans default to about 4-5 actions per data credit — [Clay blog: introducing new pricing](https://www.clay.com/blog/introducing-clays-new-pricing); [Clay University: actions & data credits](https://university.clay.com/fr/docs/actions-data-credits) (via search summary; page not directly fetchable)
- Plans: Free has 100 Data Credits and 500 Actions per month. Launch costs $185/mo ($167 annual) with 2,500 Data Credits and 15,000 Actions. Growth costs $495/mo ($446 annual) with 6,000 Data Credits and 40,000 Actions — [Landbase Clay pricing, Mar 31 2026](https://landbase.com/blog/clay-pricing); [Clay pricing page](https://www.clay.com/pricing?rd=1)
- Clay says its most-used enrichments now cost 50-90% fewer credits. Some analysts call this a cost shift rather than a cut. BYO API keys skip Data Credit charges, but the workflow still uses Actions — [Fast.io Clay pricing guide](https://fast.io/resources/clay-pricing-model-guide/); [Metronome: why Clay cut data prices by 50%](https://metronome.com/blog/pricing-model-spotlight-why-clay-cut-data-prices-by-50-to-win-the-long-game) (could not fetch; title only)
- Clay published an internal pricing memo explaining the rationale — [Clay pricing memo](https://www.clay.com/blog/clay-pricing-memo-internal) (could not fetch; contents not verified)

**Apollo**
- Apollo separates export credits (CSV/CRM push) from phone credits. Third-party breakdowns put a mobile reveal at about 8 credits and an email reveal at about 1 credit. Unused monthly credits do not roll over. Overage is commonly cited at $0.20/credit with a 250-credit ($50) minimum — [Apollo: about credits](https://www.apollo.io/pricing/about-credits); [Cognism Apollo pricing](https://www.cognism.com/apollo-io-pricing); [Salesgear Apollo pricing 2026](https://www.salesgear.io/blog/apollo-pricing/)
- Conflict: one March 2026 source says Apollo moved to a single unified credit pool. Others still describe separate buckets, and the structure may vary by account vintage — [Landbase Apollo pricing](https://www.landbase.com/blog/apollo-pricing); contrasted with [Salesgear](https://www.salesgear.io/blog/apollo-pricing/)

**Instantly (Lead Finder, formerly SuperSearch)**
- A verified work email averages about 1.5 credits: 1 credit when Instantly finds it, 2+ when it comes from a partner. Verifying contacts imported from elsewhere costs about 0.25 credits each — [Instantly help: SuperSearch credit system](https://help.instantly.ai/en/articles/11381241-supersearch-credit-system) (via search summary); [Instantly blog: enrichment pricing models](https://instantly.ai/blog/b2b-data-enrichment-pricing-models-explained/)
- Credit plans: Growth costs $47/mo for about 1.5-2K credits. Supersonic costs $97/mo for about 5-7.5K credits. Hyper costs $197/mo for about 10K-200K credits. Unused credits expire 2 months after purchase on monthly plans and 12 months after purchase on annual plans. Lead Finder is billed separately from the Outreach sending plans — [Landbase Instantly pricing, Apr 2026](https://www.landbase.com/blog/instantly-ai-pricing); [Instantly pricing.md](https://instantly.ai/pricing.md)
- Third-party guides estimate the effective cost at about $0.035-0.047 per lead. This is derived, not official — [Prospeo Instantly pricing](https://prospeo.io/s/instantly-pricing)

**Lusha, Seamless.AI, Lemlist, Amplemarket, Smartlead**
- Lusha: Pro costs $29.90/user/mo and Premium costs $69.90/user/mo, with credit-volume sliders. Annual billing is 25% cheaper — [Landbase Lusha pricing](https://www.landbase.com/blog/lusha-pricing); [Amplemarket on Lusha](https://www.amplemarket.com/blog/how-much-does-lusha-really-cost)
- Seamless.AI: about $147/mo annual is cited, but Landbase says it cannot verify this. Free-tier credit figures conflict (50 vs 1,000/yr) — [Landbase Seamless pricing](https://www.landbase.com/blog/seamless-ai-pricing)
- Lemlist: $63-87/user/mo on annual billing. Real cost runs closer to about $96 with add-ons — [Landbase Lemlist pricing](https://landbase.com/blog/lemlist-pricing); [Prospeo Lemlist pricing](https://prospeo.io/s/lemlist-pricing)
- Amplemarket: about $600/mo annual minimum, sold through a demo — [Amplemarket vs Lusha](https://www.amplemarket.com/blog/amplemarket-vs-lusha)
- Smartlead: about $32.50/mo entry tier, cited by a competitor — [Prospeo Lemlist pricing](https://prospeo.io/s/lemlist-pricing)

**Wholesale data cost (the providers' own API prices)**
- Prospeo: about $0.01 per verified email. A verified mobile costs 10 credits. Only valid or found results are billed; in one example, 30 misses out of 100 lookups cost nothing — [Fullenrich on Prospeo pricing](https://fullenrich.com/content/prospeo-pricing); [Spotsaas Prospeo review](https://www.spotsaas.com/blog/prospeo-review)
- Findymail: about 2.1-4.0 cents per verified email depending on plan. It charges only for valid results, and phone lookups cost about 10 credits — [Findymail pricing](https://www.findymail.com/pricing); [Scrupp Prospeo vs Findymail](https://scrupp.com/blog/prospeo-vs-findymail)

### Inferences
- **Clay's per-credit price:** $185 / 2,500 = about $0.074 per Data Credit on Launch, or $495 / 6,000 = about $0.083 on Growth. This treats the whole fee as data, so the true per-credit price is lower once Actions are valued.
- **Implied data markup:** an email that costs Clay or Instantly about $0.01-0.02 wholesale resells for about $0.04-0.07 to the customer. That is about a 2x-5x markup, inside the 2x-3x the user proposed. Mobile numbers carry about 8-10x the credit weight of an email, consistent with the higher wholesale cost of phones.
- **Pattern worth copying:** charge per successful result, never for a miss. Prospeo and Findymail do this wholesale and Instantly's verified-email model implies it. Weight credits by data type. Let Data Credits roll over (for example, cap at 2x the monthly amount) while platform or AI usage expires.

### Gaps
- I could not fetch Clay's internal pricing memo or Metronome's Clay analysis, so I could not confirm the exact vendor-cost-to-credit ratios Clay uses.
- I found no reliable per-credit costs or refund policies for Seamless.AI, Smartlead, Amplemarket or Lusha. Those sources are mostly competitor blogs.
- Apollo's current credit structure (unified pool vs separate buckets) is unconfirmed.

## What markups and gross margins are typical for data resellers and AI-API wrappers?

### Takeaway
Investor benchmarks put AI-product gross margins at about 45-53% (2025-2026), well below the 75%+ SaaS norm. Fast-growing AI apps sometimes run at about 25% or negative. A cost-plus engine that marks up both data and LLM costs by 2-3x lands at 50-67% gross margin on usage, which matches current AI benchmarks. Hitting SaaS-like margins requires a separate platform or seat fee.

### Cited Findings
- ICONIQ: average AI-product gross margin was 41% in 2024 and 45% in 2025, and is projected at about 52-53% in 2026 and 59% by 2027. Infrastructure and platform products are projected at 67% in 2027 versus 60% for the application layer — [ICONIQ 2026 State of AI](https://iconiq.com/growth/reports/state-of-ai-2026); [SaaStr summary of ICONIQ 2026](https://saastr.com/the-builders-economy-10-metrics-from-iconiqs-newest-2026-state-of-ai-report) (52% vs 53% differs between summaries)
- Bessemer State of AI 2025: fast-scaling "Supernovas" run about 25% gross margin, and many are negative. "Shooting Stars" run about 60% — [Bessemer State of AI 2025](https://www.bvp.com/atlas/the-state-of-ai-2025)
- Commentary cites 75%+ as the traditional "good" SaaS gross margin — [SaaStr: have AI gross margins turned the corner](https://www.saastr.com/have-ai-gross-margins-really-turned-the-corner/)
- Clay's 2026 change explicitly separates platform value (Actions) from pass-through data cost (Data Credits), and BYO keys remove the data margin entirely — [Fast.io](https://fast.io/resources/clay-pricing-model-guide/)

### Inferences
- **Markup to margin conversion:** markup m gives gross margin 1 - 1/m. So 1.5x gives 33%, 2x gives 50%, 3x gives 67%, 4x gives 75% and 5x gives 80%. This holds before payment fees (about 3% Stripe card plus 0.7% Billing), failed-lookup absorption and infrastructure.
- **Suggested default targets:** 2.5-3x on commodity data (email/company), 3-4x on premium data (mobile and intent, which have higher perceived value), and 2-3x on Claude token cost for AI agents. Target a blended usage gross margin of 60-70%, and lift the total toward 75%+ with a subscription or platform fee.
- **Pass-through vs markup on AI:** Clay's BYO-key approach shows a pass-through option is expected by power users. Consider offering BYO keys on top tiers while still charging a platform fee.

### Gaps
- I found no authoritative founder or investor source giving a specific "standard" markup multiple for B2B data resellers. The 2x-5x figure is inferred from comparing retail and wholesale prices.
- I did not fetch the full ICONIQ or Bessemer reports; figures come from the reports' landing pages and summaries.

## What are current Anthropic API prices, and do Anthropic's terms allow building and charging for products on the API?

### Takeaway
As of December 2026, the official pricing page lists Opus 5.5 at $4/$20, Sonnet 5.5 at $2/$10 and Haiku 5.5 at $0.10/$0.50 per million input/output tokens. Batch runs at 50% off, and cache hits cost 0.05-0.1x input. The Commercial Terms explicitly allow powering products for your own customers. They forbid reselling raw API access without approval, building competing products, and training competing models.

### Cited Findings
Source for all prices below: [Claude API pricing docs](https://platform.claude.com/docs/en/about-claude/pricing), fetched 2026-12-16.

- **Per-model prices (per MTok, input/output):**

| Model | Input / Output | Notes |
| :--- | :--- | :--- |
| Claude Fable 5.2 | $8 / $40 | |
| Claude Fable 5.1 | $10 / $50 | |
| Claude Opus 5.5 | $4 / $20 | |
| Claude Opus 5 | $5 / $25 | Opus 4.5-4.8 are also $5 / $25 |
| Claude Sonnet 5.5 | $2 / $10 | |
| Claude Sonnet 5 | $2 / $10 | Launch price made permanent; the planned Sep 1, 2026 rise to $3/$15 was cancelled |
| Claude Sonnet 4.6 | $3 / $15 | |
| Claude Haiku 5.5 (prompts ≤100K tokens) | $0.10 / $0.50 | |
| Claude Haiku 5.5 (prompts >100K tokens) | $0.50 / $2.50 | |
| Claude Haiku 4.5 | $1 / $5 | |

- **Modifiers:**
  - Batch API: 50% off input and output, for example Opus 5.5 $2/$10 and Haiku 5.5 $0.05/$0.25.
  - Prompt caching: 5-minute writes cost 1.25x input and 1-hour writes cost 2x. Cache reads cost 0.1x on most models and 0.05x on Opus 5.5 and Sonnet 5.5.
  - US-only inference (`inference_geo`): 1.1x.
  - Fast mode on Opus 5.5: $8/$40.
  - Web search: $10 per 1,000 searches.
  - Managed Agents runtime: $0.08 per session-hour.
- **Tokenizer:** Claude 4.7+ models use a tokenizer that produces about 30% more tokens for the same text. This matters for cost-per-task estimates.
- **Billing and discounts:** there is no free tier, and the minimum credit purchase is $5. Volume and enterprise discounts are negotiated case by case.
- **Commercial Terms (header dated Jun 17, 2025)** — [Anthropic Commercial Terms](https://www.anthropic.com/legal/commercial-terms):
  - Customers may use the Services to "power products and services Customer makes available to its own customers and end users" (A.1).
  - Customers may not "resell the Services except as expressly approved by Anthropic," build a competing product, or train competing models (D.4).
  - Use must comply with the Usage Policy (D.2).
  - Customers must tell users that Outputs may be inaccurate (D.3) and are responsible for all account activity (D.5).
  - Customers indemnify Anthropic for claims arising from their users' inputs and misuse (K.2).
- **Third-party corroboration:** an Oct 20, 2026 Finout snapshot matches the official prices (Opus 5.5 $4/$20, Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50) — [Finout Anthropic pricing](https://finout.io/blog/anthropic-api-pricing). Older third-party pages list outdated figures, such as Sonnet 4.6 at $3/$15 as current — [CloudZero](https://www.cloudzero.com/blog/claude).

### Inferences
- **Allowed:** selling AI agents (research, personalization, reply handling) inside Layveo with a markup on token cost is a product built on the API, which A.1 permits.
- **Not allowed without approval:** exposing a generic "Claude API proxy" that customers call directly with marked-up tokens looks like reselling the Services under D.4.
- **Pricing unit:** price AI per agent task or outcome (for example, "1 personalized email = X credits"), not per raw token. This keeps the offer clearly a product, insulates customers from tokenizer and model changes, and lets margin improve as model prices fall. For example, Haiku 5.5 is 10x cheaper than Haiku 4.5.
- **Worked example:** an agent call with 5K input and 1K output tokens on Sonnet 5.5 costs about $0.01 + $0.01 = $0.02. At a 3x markup, the customer pays about $0.06. On Haiku 5.5 the same call costs about $0.001.

### Gaps
- I did not review the Usage Policy in detail. Specific restrictions relevant to automated outreach or lead generation, such as rules on spam or impersonation in high-volume messaging, should be checked separately.
- I did not confirm whether an Anthropic reseller or partner approval program exists for white-label API access.

## What are best practices for usage-based billing (credits, versioning, effective dates, refunds, caps, Stripe)?

### Takeaway
Use a single customer-facing credit currency with a fixed credit-to-dollar ratio. Keep an internal versioned rate card per provider and action with effective dates, and charge only on successful results. Stripe Billing Credits (credit grants with priority and expiry, applied to metered prices) can carry the prepaid balance.

### Cited Findings
- **Stripe credit grants:**
  - A credit grant holds prepaid or promotional credits and applies only to metered prices that report usage via Meters.
  - Grants can be scoped to specific prices or a price type, and apply after discounts but before tax.
  - Priority runs from 0 (highest) to 100. Ties go to the earlier effective date, then the earlier creation date.
  - Credits never expire unless an expiry is set.
  - Grants can be voided only if unapplied, and credit notes do not restore applied grants.
  - Parts of this feature are in public or private preview.
  - Sources: [Stripe billing credits docs](https://docs.stripe.com/billing/subscriptions/usage-based/billing-credits); [Credit grant API](https://docs.stripe.com/api/billing/credit-grant); [Stripe changelog: priority](https://docs.stripe.com/changelog/acacia/2025-02-24/billing-credits-priority); [Stripe credits-based pricing model](https://docs.stripe.com/billing/subscriptions/usage-based/use-cases/credits-based-pricing-model)
- **Competitor patterns:**
  - Rollover: Clay rolls Data Credits over up to 2x the monthly amount, and Actions do not roll over — [Clay via Landbase](https://landbase.com/blog/clay-pricing).
  - Expiry: Instantly credits expire 2 or 12 months after purchase — [Landbase Instantly](https://www.landbase.com/blog/instantly-ai-pricing).
  - Overage: Apollo has no rollover and charges $0.20/credit with a $50 minimum — [Cognism](https://www.cognism.com/apollo-io-pricing).
- **Charge only on success:** wholesale email finders (Prospeo, Findymail) bill only valid or found results — [Spotsaas Prospeo](https://www.spotsaas.com/blog/prospeo-review); [Findymail pricing](https://www.findymail.com/pricing).

### Inferences (recommended design for Layveo)
1. **Customer currency:** 1 credit = a fixed retail value, for example $0.01 or $0.05.
   - Sell plan bundles with volume discounts, plus top-ups at a slightly higher per-credit price.
   - Roll over subscription credits up to 1-2x the monthly allotment. Expire top-ups after 12 months.
   - Never change the dollar value of a credit. Change the credit cost of actions instead.
2. **Admin rate card (versioned):**
   - Table fields: provider, action (email, mobile, company, AI model and task), unit cost in USD, markup multiplier or fixed price, minimum credits per action, and effective_from / effective_to.
   - Each usage event records the rate_card_version_id it was priced at, for auditability.
   - A new version takes effect at a future date. Notify customers about 14-30 days ahead of increases.
3. **Grandfathering:** credits already purchased keep their dollar value. Only the credits-per-action price changes on the effective date. Optionally honor the old rates for a plan term on annual contracts.
4. **Charge formula:** credits = max(min_credits, ceil(unit_cost × markup / credit_value)).
   - For AI, compute unit_cost from actual input, output and cached tokens × the model rate × markup, so model price drops automatically flow into margin or price.
   - Alternatively, fix credits per agent task and review margins monthly.
5. **Failed lookups:** use a reserve-then-settle flow. Hold estimated credits, charge on success, release on not-found or error, and absorb the vendor's miss costs in the markup.
6. **Spend controls:** set per-workspace and per-user monthly credit caps, alerts at 50/80/100%, optional hard stops, and auto top-up with a cap.
7. **Waterfall:** try the cheapest provider first and fall back to the next. Charge the customer a single blended price per successful result, so provider choice stays hidden (white label).

### Gaps
- I found no direct sources on grandfathering or price-change notice periods used by Clay or Apollo. The recommendations above are standard practice, not cited.

## What billing infrastructure options exist (Stripe Billing, Orb, Metronome, Lago) and what do they cost?

### Takeaway
Stripe Billing (0.7% of billing volume, Meters API up to 100M events/month included, Billing Credits) is enough for an MVP credit system. Metronome is now part of Stripe as an add-on for complex contracts. I found no verified pricing for Orb or Lago.

### Cited Findings
- **Stripe Billing:**
  - The pay-as-you-go plan costs 0.7% of Billing volume. A monthly subscription option with volume tiers requires a 1-year contract.
  - The Meters API includes up to 100M events per month.
  - Sources: [Stripe Billing pricing](https://stripe.com/en-us/billing/pricing); [Stripe usage-based billing](https://stripe.com/billing/usage-based-billing)
- **Metronome:** now part of Stripe and offered as an add-on to Stripe Billing. It supports credit-based pricing, enterprise contracts and hybrid models — [Stripe Billing pricing](https://stripe.com/en-us/billing/pricing)

### Inferences
- For Layveo's MVP, keep the credit ledger and rate card in Layveo's own database: an immutable debit/credit ledger keyed by workspace, with rate-card versions and holds for in-flight lookups. Use Stripe Checkout or Subscriptions for selling credit packs and plans. Use Stripe Billing Credits and Meters only if postpaid overage invoicing is needed.
- Payment processing (about 2.9% + $0.30 per card charge in the US, standard Stripe; not re-verified here) plus the 0.7% Billing fee should be added to cost of goods sold when setting markups.

### Gaps
- Orb pricing and Lago pricing (open-source self-hosted vs cloud) could not be verified: withorb.com was unreachable and searches returned nothing.
- Metronome add-on pricing was not published in the results found.
