# B2B people and company database providers for resale and white-labelling (as of December 2026)

> **Method note:** The session network blocked direct fetches of most vendor sites (peopledatalabs.com, apollo.io, moltsets.com, crustdata.com, explorium.ai, nubela.co). The only official page fetched in full was treg.to, plus its Terms. Everything else comes from web-search summaries. Those summaries mix official pages (each marked **[official]**) with third-party blogs, review sites and competitor marketing (marked **[3rd-party]**). Many of the third-party sources are competitors (ZoomInfo "pipeline", Explorium, Crustdata, Frontal, Enrich.so) and have a commercial interest. Treat all prices as indicative and confirm them on the vendor's pricing page before signing anything. To fetch the official pages directly, the allowlist needs peopledatalabs.com, apollo.io, moltsets.com, crustdata.com and nubela.co.

## Q1. Which providers exist, what data do they offer, and how much coverage?

### Takeaway
There are three practical classes of source:
- **Contact-data APIs** (Apollo, PDL, MoltSets, Lusha, RocketReach, Cognism, Crustdata). These return work and personal emails and mobile numbers.
- **Raw profile and firmographic data** (Coresignal, Bright Data datasets). These are cheap per record but come with few or no contact fields.
- **Aggregators** (Treg). These pass upstream providers through at cost.

Two of the providers in the brief have changed status. **Explorium AgentSource was discontinued on 2 December 2026**, and **Proxycurl shut down in July 2025** after LinkedIn sued it.

### Cited Findings

**Treg (treg.to)**
- Treg describes itself as "OpenRouter for agent tools and data, pay per call". It offers "4,300+ data & tools" behind one key, called as `https://treg.to/call/<endpoint-id>` with an `X-Treg-Token` header. It is open source on GitHub, supports SSO (SAML/OIDC), per-customer budgets and a per-call max-cost header (`X-Treg-Route-Max-Cost`), and offers "Zero Data Retention". **[official]** — [treg.to](https://treg.to)
- Treg is an aggregator, not a database. Its Terms list connected providers such as Google Search Console, Google Analytics, Google Business Profile, Google Ads, YouTube, LinkedIn, Slack, X, and "any API you register yourself". It publishes no record counts of its own. **[official]** — [treg.to/terms](https://treg.to/terms)

**Apollo.io API**
- People search costs 0 credits. People enrichment costs 1–9 credits and is charged only when billable data is found: 1 for an email, plus 8 if a mobile number comes back. Organization enrichment is about 1 credit. API access is included on every plan, including Free, and draws on the same credit pool as the app. **[3rd-party]** — [Articuler](https://www.articuler.ai/resources/compare/apollo-pricing/), [DataMagnet](https://www.datamagnet.co/post/apollo-api-endpoints-credits-rate-limits/), [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/apollo-api-review)
- Waterfall enrichment typically costs 1–4 credits for email and 8–25 for phone. Some configurations exceed 20 credits for email or 45 for phone. **[3rd-party]** — [Generect](https://generect.com/blog/apollo-enrichment-api/)

**People Data Labs (PDL)**
- PDL's billing unit is one Person Enrichment credit per successful match. Misses are not charged. **[official docs, via search snippet]** — [PDL docs](https://docs.peopledatalabs.com/docs/pricing-detail)
- Contact fields (emails and phones) may require additional Person Identify calls. **[3rd-party, unverified]** — [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/people-data-labs-pricing)

**Coresignal**
- Coresignal provides raw employee, company and job-posting data through its API and as bulk datasets. Contact enrichment is an add-on: about 10 credits per email found in one account, and 1 credit per verified work email plus 10 per phone in another. The sources conflict on credit costs. **[3rd-party]** — [GTM Arena](https://www.gtmarena.ai/providers/coresignal), [Crustdata review](https://crustdata.com/reviews/coresignal)

**Crustdata**
- Crustdata markets a "People Data API: Search and Enrich 1B+ Profiles". **[official]** — [crustdata.com/people-api](https://crustdata.com/people-api)
- Credit costs:
  - A base person profile costs 1 credit, and research add-ons raise it to a maximum of 4.
  - The social_posts add-on costs 5 credits (gated beta).
  - Search costs 0.03 credits per result.
  - Live enrichment costs 7 credits, and searches that return nothing are free.
  - **Contact enrichment (emails and phones) is Enterprise-only**; self-serve keys get a 403.
  - **[official docs via search]** — [Crustdata docs](https://docs.crustdata.com/person-docs/enrichment/introduction), [Contact enrich docs](https://docs.crustdata.com/person-docs/contact/enrich)
- Crustdata is described as an active Proxycurl replacement with SOC 2 and GDPR compliance. **[3rd-party]** — [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/proxycurl-vs-crustdata)

**Explorium (AgentSource)**
- **AgentSource was discontinued on 2 December 2026.** Unused credits are refunded, and account data is to be deleted by 31 December 2026. **[3rd-party reports of an official notice]** — [Reachkit](https://reachkit.ai/directory/tools/explorium), [SyncGTM](https://syncgtm.com/blog/explorium-review-2026)
- The last published pricing was in credit packs. Lite was a new $29.99 tier. Starter was $149.99 for 5,000 credits, raised from $99.99 in September 2026. A record cost 1 credit, an email 2 credits, and a phone or email+phone 5 credits. **[3rd-party]** — [PricingSaaS](https://pricingsaas.com/companies/explorium/diffs/2026W37)

**Bright Data (LinkedIn/B2B datasets)**
- The LinkedIn People Profiles dataset is quoted at 675M–912M+ public records with 42 fields (the count varies by page). It starts at **$250 for 100K records (about $0.0025/record)** as a one-time purchase, and free samples are available. **[official]** — [Bright Data LinkedIn datasets](https://brightdata.com/products/datasets/linkedin), [Profiles](https://brightdata.com/products/datasets/linkedin/profiles)
- A docs order form shows **$0.0006/record**. That conflicts with the $0.0025 figure, and the gap is unexplained. **[official docs, unverified context]** — [Bright Data docs](https://docs.brightdata.com/products/marketplace/purchase-options)
- The Scraper API costs about $1.50 per 1,000 records. Subscription discounts are reported at about 25% for biannual, 50% for quarterly and 80% for monthly refreshes. Signup requires KYC, which can take up to 3 business days. **[3rd-party]** — [UnAPI](https://unapi.so/linkedin/bright-data-linkedin-pricing/), [webscraping.cc](https://webscraping.cc/blog/linkedin-data/)
- These datasets are public-profile data and do not include verified emails or phones. That is an inference from the 42-field profile schema; no contact fields are advertised.

**MoltSets (moltsets.com)**
- MoltSets covers people, companies and business emails in 200+ countries, with most records outside the US. Personal emails are **US-only**. **[official, from the MoltSets MCP server instructions in this environment]**
- Its tools are: search people and companies; LinkedIn URL to business, personal or best email; LinkedIn URL to mobile; reverse email lookup; IP to company; email validation; and website scrape. **[official, MoltSets MCP tool list in this environment]**

**Lusha / RocketReach / Cognism**
- **Lusha:** a free tier with 40 credits/month includes the API. Starter is $37.45/month billed yearly. A credit covers a verified email at 1 credit or a phone at 5 credits through the API (10 in the web app). **[3rd-party]** — [Activepieces](https://www.activepieces.com/blog/lusha-pricing-plans-credits-costs-in-2026), [Supered](https://www.supered.io/blog/lusha-pricing/)
- **RocketReach:** API access needs the Ultimate plan, about $207/month billed annually or about $2,099/year, or a custom Team plan. **[3rd-party]** — [MarketIntelligenceTools](https://marketintelligencetools.com/compare/rocketreach-alternatives/)
- **Cognism:** no public price. The Vendr median contract is about $32,750/year, and another estimate is about $15K/year platform fee plus $1,500/seat. **[3rd-party]** — [getsliq](https://getsliq.com/blog/cognism-alternatives), [Enrich.so](https://www.enrich.so/blog/best-cognism-alternatives)

**Proxycurl and its successors**
- Proxycurl shut down around **4 July 2025** after LinkedIn sued it (filed January 2025). The CEO said fighting the case wasn't viable. Nubela, Proxycurl's parent, has also been named in litigation. **[3rd-party / press]** — [StartupHub](https://www.startuphub.ai/ai-news/startup-news/2025/the-1-linkedin-scraping-startup-proxycurl-shuts-down), [Bloomberg Law](https://news.bloomberglaw.com/artificial-intelligence/linkedins-war-against-bot-scrapers-ramps-up-as-ai-gets-smarter), [Nubela blog](https://nubela.co/blog/goodbye-proxycurl/)
- Nubela's site now promotes "NinjaPear API V2". I could not fetch it, so its scope and pricing are unknown (see Gaps). — [nubela.co](https://nubela.co/blog/goodbye-proxycurl/)
- Replacements commonly named are Crustdata, Bright Data, PDL, and scraper wrappers (Apify, Scrapingdog, LinkDAPI, Unipile, LinkedAPI). The scraper-based options carry the same LinkedIn-litigation risk. LinkedIn is also pursuing ProAPIs. — [Unipile](https://www.unipile.com/proxycurl-alternative/), [Bright Data blog](https://brightdata.com/blog/web-data/proxycurl-alternatives), [Bloomberg Law](https://news.bloomberglaw.com/artificial-intelligence/linkedins-war-against-bot-scrapers-ramps-up-as-ai-gets-smarter)

**Additional option found: DataForB2B (dataforb2b.ai)**
- DataForB2B sells an "Embedded B2B Data API — White-Label Data Layer" tier **from $1,999/month**. The tier includes a licence to resell or embed, dedicated rate limits, an SLA and a DPA. Contact credits are **$0.03 per personal email and $0.15 per mobile found, with nothing charged on a miss**. **[vendor's own claim]** — [dataforb2b.ai](https://dataforb2b.ai/solutions/embedded-b2b-data-api)

### Inferences
- For a reseller, the cheapest coverage for discovery and search is Apollo (search is free), Crustdata (0.03 credits per search result) or Bright Data bulk datasets. For contact data (emails and mobiles), the real options are Apollo, PDL, MoltSets, Lusha and DataForB2B. Coresignal and Bright Data are useful for firmographics and job-change signals but not for verified contacts.
- Explorium should be dropped from the shortlist because the service is closed.

### Gaps
- The record counts and freshness for Apollo (often cited as 275M+ contacts), PDL (often cited as 3B+ profiles), Lusha and RocketReach were not verified from official pages in this session, so no figure is given for them.
- Treg's catalog was not inspected. I could not confirm which B2B data vendors (for example Apollo or PDL) are routed through Treg, or at what per-call prices.
- NinjaPear (Nubela's post-Proxycurl product) has unknown scope and pricing.

## Q2. API mechanics and unit cost at scale (approximate USD per enriched person and per verified work email)

### Takeaway
On list prices, the cheapest contact-grade sources are:
- MoltSets: a flat $27–$997/month with usage windows, plus $0.15 per phone.
- PDL: about $0.20–$0.28 per matched record.
- Coresignal at scale: well under $0.01 per core record, but without contacts.
- Bright Data datasets: $0.0006–$0.0025 per profile, with no contacts.

Mobile numbers are the expensive item everywhere, at about $0.15 or more per number found.

### Cited Findings

**PDL**
- Pro plan: about **$98/month for 350 credits (about $0.28/credit)**, falling to about $0.25 at higher tiers, or about $0.224–$0.20 on annual billing. Above 100K credits, pricing goes to sales. Charges apply only on a match. **[3rd-party]** — [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/people-data-labs-pricing), [FullEnrich](https://fullenrich.com/content/people-data-labs-pricing)
- PDL is often listed at about $1K/month for API bulk enrichment. **[3rd-party]** — [linkedapi.io](https://linkedapi.io/guides/proxycurl-alternatives)

**Coresignal**
- Self-serve plans run from **$49/month (Mini, 2,500 credits)** to **$5,000/month (Elite, 10M credits)**, with a 7-day trial of 2,000 credits. Datasets start at about $1,000. **[3rd-party]** — [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/coresignal-pricing), [SaaSTracker](https://saastracker.org/products/coresignal)
- A full employee record costs about 20 credits, and Multi-Source API requests cost 2 credits instead of 1. That gives about $0.20–$0.39/record on the entry plan and about $0.005 per core record at the Elite tier. **[3rd-party]** — [GTM Arena](https://www.gtmarena.ai/providers/coresignal), [b2bprofileapi](https://b2bprofileapi.com/guides/coresignal-pricing)

**Crustdata**
- New accounts get $20 in free credits. Enterprise plans are "from four figures a month". Credits expire after 6 or 12 months; the sources conflict. **[3rd-party]** — [Frontal](https://frontal.so/gtm-apis/enrichment-apis/crustdata-api-review), [Reversecontact](https://www.reversecontact.com/blog/crustdata-alternatives)

**MoltSets**
- MoltSets offers a free tier with 1,000 API calls and no card. The paid plans are:
  - **Solo $27/month:** 1,000 enrichment and 500 search records per 5-hour window.
  - **Pro $97:** 15,000 enrichment records per window.
  - **Team $397:** 150,000.
  - **Max $997:** 225,000.
  - Every plan is described as "unlimited data with usage limits per 5-hour window".
  - **Phone tokens cost $0.15 each** (180 for $27/month).
  - **[official pricing page via search]** — [moltsets.com/pricing](https://moltsets.com/pricing/)
- Mid-2026 reviews described the product as closed beta and said rate limits were the binding constraint. **[3rd-party, possibly stale]** — [The Automations Guide](https://theautomationsguide.com/blog/2026-07-23-moltsets-cheap-b2b-contact-data-api/)
- On a not_found result, MoltSets charges no balance or record allowance; the call counts only as a request. It also has a batch mode and concurrency limits. **[official, MoltSets MCP server instructions]**

**Apollo**
- Professional costs **$79/user/month billed annually**. Email reveal costs 1 credit and a mobile costs 8 credits. Nothing is charged when no billable data is returned. **[3rd-party]** — [Articuler](https://www.articuler.ai/resources/compare/apollo-pricing/), [Cotera](https://cotera.co/articles/apollo-io-pricing-guide)

**Bright Data**
- Dataset pricing is about **$0.0025/record**, or $250 per 100K. **[official]** — [Bright Data](https://brightdata.com/products/datasets/linkedin)

**Treg**
- Treg charges "No subscription, pay per call" at "provider rate + $0.000 markup", and says it earns from vendor volume discounts. **[official]** — [treg.to](https://treg.to)

**DataForB2B**
- $0.03 per personal email and $0.15 per mobile, charged only when found, on the white-label tier at $1,999+/month. **[vendor claim]** — [dataforb2b.ai](https://dataforb2b.ai/solutions/embedded-b2b-data-api)

**Lusha**
- Starter is $37.45/month billed yearly with 4,800 credits. I could not determine whether that is a monthly or yearly allotment, so the price per credit is unresolved. **[3rd-party]** — [Activepieces](https://www.activepieces.com/blog/lusha-pricing-plans-credits-costs-in-2026)

### Inferences
Approximate costs, each derived from the figures above:
- **PDL:** about $0.20–$0.28 per enriched person; emails may need extra Identify calls.
- **Coresignal:** about $0.005–$0.39 per record depending on tier; verified email about 10 extra credits (about $0.005–$0.20).
- **MoltSets:** at Pro ($97) fully used within the 5-hour windows, the marginal cost per business-email enrichment is a fraction of a cent. Mobiles cost $0.15. This is very cheap, but the fixed window caps throughput, and the product has beta and terms risk.
- **Apollo:** per-credit price depends on the plan's credit allotment, which I did not find. Mobile is 8× the cost of email.
- **Markup:** for a credit-markup formula (for example cost × 2–3), the cost basis should be stored per data type (search result, email, mobile, company record). Unit costs differ by 10–100× across those types.
- **Bulk endpoints:** Bright Data (bulk datasets), PDL (bulk enrichment) and MoltSets (batch calls) all have bulk options. Apollo also offers bulk_match for up to 10 records per call (inferred from its MCP tool list in this environment, not from docs).

### Gaps
- Apollo's per-credit dollar price and API rate limits were not verified from Apollo's own page.
- Crustdata's dollar price per credit is unpublished or not found.
- Lusha's credit period (monthly or yearly) is unresolved.
- Real-world match rates from G2 or Reddit were not collected because of the call budget and blocked fetches.
- Bright Data's $0.0006 and $0.0025 per-record figures are unreconciled.

## Q3. Can we legally resell or white-label each provider's data? (ToS, partner programs, GDPR/CCPA)

### Takeaway
None of the low-cost self-serve plans clearly grants resale or white-label rights.
- **Apollo** and **MoltSets** both say resale or client delivery needs a separate agreement, and Apollo has a dedicated Data Reseller Program.
- **PDL's** position is contested: it may allow showing data inside your own product but not resale, and partner contracts ban sublicensing.
- **Treg** allows using its API inside your product, but passes upstream resale limits through to you.
- **DataForB2B** is the only vendor found that sells an explicit white-label licence off the shelf.
- **Explorium** offered resale rights on custom plans but is now closed.
- Expect OEM deals to carry minimums of $50K+ (a third-party claim).

### Cited Findings

**Apollo**
- Apollo's own help article says powering a customer-facing product, sharing data with customers, or reselling data **requires a separate agreement with custom pricing**. The API terms require authorization for product or service integrations. **[official via search]** — [Apollo Insights](https://www.apollo.io/insights/how-can-i-use-the-apollo-api-as-a-data-source-for-my-own-application), [Apollo API Terms](https://www.apollo.io/terms/api)
- Apollo runs a **Data Reseller Program** at apollo.io/partners/api-reseller. The page could not be fetched, so its eligibility and pricing are unknown. **[official]** — [Apollo Data Reseller Program](https://www.apollo.io/partners/api-reseller)
- Apollo has a DPA dated 4 November 2025. **[official]** — [apollo.io/dpa](https://apollo.io/dpa)

**PDL**
- Partner contracts built on PDL forbid resale. Primer's terms say "Customer shall not: resell, sublicense, distribute or otherwise provide access to the PDL Services", and GoHighLevel restricts reselling PDL-sourced data. — [Primer third-party terms](https://www.sayprimer.com/third-party-terms), [GoHighLevel ToS](https://www.gohighlevel.com/terms-of-service)
- Third-party accounts of PDL's own terms conflict:
  - Frontal says the standard subscription lets you show PDL data to your customers inside your product, but is "not a resale license" and prohibits competing products. — [Frontal](https://frontal.so/gtm-apis/enrichment-apis/people-data-labs-api-review)
  - Another source says the API and Snowflake terms "explicitly forbid reselling or creating competitive data products". — [Ireland Brief](https://irelandbrief.org/tech/people-data-labs-free-dataset/)
  - A GitHub legal analysis flags ambiguity in PDL's "competing use" clause. — [GitHub issue #230](https://github.com/singi-labs/sifa-workspace/issues/230)

**Treg**
- Section 07 of the Terms allows using the hosted API "inside your own product". It describes this as "calling our API, not reselling it". It also says "The upstream provider's own limits on reselling its data still apply." Section 05 says "Some providers restrict reselling, redistributing, or storing their data", and you "must follow each provider's terms". White-labelling is not mentioned, and the Terms say nothing about GDPR or a DPA. **[official]** — [treg.to/terms](https://treg.to/terms)

**MoltSets**
- The MoltSets blog says agencies may use the service for clients with each client's authorization and deliver data for that client's own use. **Reselling data or the service needs a separate agreement.** **[official blog via search]** — [MoltSets blog](https://moltsets.com/blog/best-data-enrichment-tools-for-startups-and-agencies/)
- The Terms of Service say the customer may not use the Service if it is "a competitor of MoltSets, as MoltSets determines in its sole discretion". They give no refunds for partially used service, and personal-information processing is governed by the MoltSets Data Protection Addendum. **[official]** — [MoltSets ToS](https://moltsets.com/terms-of-service/)
- MoltSets has a compliance page covering SOC 2, CCPA and GDPR, but its contents were not retrieved. — [moltsets.com/compliance](https://moltsets.com/compliance/)
- The MoltSets acceptable-use rules say the data is for business use only (sales, marketing, recruiting, research), and the user must have a lawful basis to contact people. **[official, MoltSets MCP server instructions]**

**Crustdata**
- Crustdata states no redistribution position on its pricing or docs pages. Third parties say resale or raw-export rights need an Enterprise agreement. **[3rd-party]** — [Frontal](https://frontal.so/gtm-apis/alternatives/crustdata-alternatives)
- A third party describes Crustdata as SOC 2 and GDPR compliant. **[3rd-party]** — [ZoomInfo pipeline](https://pipeline.zoominfo.com/sales/proxycurl-vs-crustdata)

**Coresignal / Bright Data**
- I found no resale or redistribution terms for either in the search results. — [ZoomInfo pipeline (Coresignal)](https://pipeline.zoominfo.com/sales/coresignal-pricing), [UnAPI (Bright Data)](https://unapi.so/linkedin/bright-data-linkedin-pricing/)
- Bright Data has the only "positive legal record" among the Proxycurl alternatives. That claim comes from Bright Data's own blog. **[vendor claim]** — [Bright Data blog](https://brightdata.com/blog/web-data/proxycurl-alternatives)

**Explorium**
- Explorium said it "offers resale rights on custom plans with one agreement covering 50+ sources". Its APIs were embedded in Outreach's AI Prospecting Agent in March 2025. The service is now closed. **[vendor claim / 3rd-party]** — [Nebor](https://www.nebor.ai/tools/explorium), [Explorium resale blog](https://www.explorium.ai/blog/data-for-gtm/b2b-data-api-resale-rights-licensing-what-product-builders-need-to-know-now-in-2026/)
- The same Explorium blog makes several general claims about the market:
  - Most API ToS restrict resale by default.
  - Legacy providers (Apollo, ZoomInfo, Clearbit) prohibit redistribution under standard terms.
  - OEM or reseller licences "often require $50K+ minimums and 6–12 month negotiation".
  - Under full white-label, the reseller carries full compliance and indemnification responsibility.
  - These are competitor claims and are unverified. — [Explorium blog](https://www.explorium.ai/blog/data-for-gtm/b2b-data-api-resale-rights-licensing-what-product-builders-need-to-know-now-in-2026/)

**DataForB2B**
- DataForB2B's white-label tier from $1,999/month "includes the licence to resell or embed the data" plus a DPA. **[vendor claim]** — [dataforb2b.ai](https://dataforb2b.ai/solutions/embedded-b2b-data-api)

**Lusha / RocketReach / Cognism**
- I found no resale or OEM terms for any of them in the search results. Cognism is sold only on custom annual contracts. — [getsliq](https://getsliq.com/blog/cognism-alternatives)

### Inferences
- The legally safe options for a white-labelled Layveo with credits and markup:
  - **(a)** Negotiate Apollo's Data Reseller Program.
  - **(b)** Buy an explicit OEM or white-label licence, such as DataForB2B's $1,999+/month tier, or a custom enterprise deal with PDL, Crustdata or Coresignal.
  - **(c)** Use a "bring your own key" model, where each customer connects their own Apollo, MoltSets or other account. Layveo then charges for software and AI rather than reselling data. This sidesteps most resale clauses.
- Reselling through Treg does not remove upstream restrictions, because Treg's own Terms pass them through.
- Scraper-based LinkedIn sources (Proxycurl-style) carry real litigation risk for a reseller, given LinkedIn's suits against Proxycurl and ProAPIs.
- On GDPR, the reseller becomes a controller, or at minimum a distributor, of personal data. A DPA from each upstream vendor plus Layveo's own opt-out handling would be needed. Apollo and MoltSets have DPAs, and DataForB2B advertises one.

### Gaps
- The full text of the Apollo API Terms resale clause, and the Data Reseller Program details, could not be fetched.
- PDL's current master subscription agreement is not publicly confirmed, so its resale position is unresolved.
- The Coresignal, Bright Data, Lusha, RocketReach and Cognism resale and OEM terms were not found.
- The contents of the MoltSets DPA and compliance page, and its data sourcing, were not retrieved.
- Treg's privacy policy and GDPR posture are unknown.
- Legal interpretation was not attempted; these terms need review by counsel.
