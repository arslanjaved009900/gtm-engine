# Legal and compliance risks: Layveo reselling B2B contact data (white-labelled) and running cold email for customers

Research date: 16 December 2026. This is not legal advice. Items marked [LAWYER] need sign-off from qualified counsel (UK/EU data protection and US privacy) before launch. Research limits: the ICO site (ico.org.uk) and apollo.io could not be fetched directly from this session (network allowlist), so ICO and Apollo positions below rely on search-result extracts and secondary sources. Those hosts need to be allowed in the session's network settings to verify the primary text.

## 1. GDPR / UK GDPR: lawful basis, Article 14 notices, controller roles, enforcement

### Takeaway
B2B prospect data about named people is personal data under GDPR/UK GDPR, and "it's business data" is not an exemption. Legitimate interest can work for B2B prospecting (the CJEU confirmed in Oct 2024 that a purely commercial interest can qualify), but regulators are actively fining data brokers for scraping, poor transparency (Article 14 notices) and long retention. Kaspr (EUR 240k, Dec 2024) is the closest analogue to what Layveo would resell.

### Cited Findings
- CNIL fined Kaspr EUR 240,000 (decision 5 Dec 2024, published 19 Dec 2024), in particular for collecting LinkedIn users' contact details even where users had masked them or limited visibility to 1st/2nd-degree connections. The CNIL considered these collected unlawfully. — [CNIL](https://www.cnil.fr/en/data-scraping-kaspr-fined-eu240000); [EDPB](https://www.edpb.europa.eu/news/data-scraping-french-supervisory-authority-fined-kaspr-eu240-000_en)
- Kaspr breaches also included retention (contacts kept 5 years from each data update) and transparency (notices given in English only, judged not transparent/comprehensible). Kaspr was ordered to stop collecting data from people who limited visibility and delete it, with a deadline of 18 June 2025. Database about 160 million contacts. The decision was adopted in cooperation with other EU authorities. — [CNIL](https://www.cnil.fr/en/data-scraping-kaspr-fined-eu240000)
- Note: some EDPB language pages show EUR 200,000. CNIL's own page and the main EDPB English release say EUR 240,000. — [EDPB EUR 200k variant](https://www.edpb.europa.eu/news/data-scraping-french-sa-fined-kaspr-eu200-000_en)
- Article 14 (data obtained indirectly): the Polish DPA fined Bisnode (now Dun & Bradstreet) about PLN 943,000 (around EUR 220,000) in 2019 for not informing people whose data it took from public registers. Bisnode argued notifying by post/phone was "disproportionate effort" (Art. 14(5)). — [UODO](https://uodo.gov.pl/en/553/1572); [TechCrunch](https://techcrunch.com/2019/03/30/covert-data-scraping-on-watch-as-eu-dpa-lays-down-radical-gdpr-red-line)
- Bisnode outcome: the Polish Supreme Administrative Court (Sept 2023) held Bisnode was obliged to comply with Article 14, but only for people actively running (or with suspended) business activity at the time, and annulled the fine itself because the number of affected people drove its size. — [UODO](https://bip.uodo.gov.pl/en/553/1572). A Dun & Bradstreet statement says a lower court repealed the entire fine. The sequence of rulings is unclear. — [D&B Poland](https://www.dnb.com/pl-pl/newsy-artykuly/decyzja-urzedu-ochrony-danych-osobowych-w-sprawie-bisnode.html)
- Dutch DPA fined Clearview AI EUR 30.5m (decision 16 May 2024, announced 3 Sept 2024) for a scraped database. Breaches were Art. 5(1) and Art. 6(1). The DPA rejected the "no EU presence" defence because the data covers Europeans, warned that Dutch organisations using Clearview could themselves be fined, and said it would look at holding management personally liable. — [EDPB](https://www.edpb.europa.eu/news/national-news/2024/dutch-supervisory-authority-imposes-fine-clearview-because-illegal-data_fr); [TechCrunch](https://techcrunch.com/2024/09/03/clearview-ai-hit-with-its-largest-gdpr-fine-yet-as-dutch-regulator-considers-holding-execs-personally-liable); [DutchNews](https://www.dutchnews.nl/2024/09/dutch-privacy-watchdog-fines-clearview-e30-5m-for-database/)
- Legitimate interest: CJEU C-621/22 KNLTB (4 Oct 2024) held that a purely commercial interest can be a legitimate interest under Art. 6(1)(f), if lawful and it passes the balancing test. — [CMS](https://cms.law/en/nld/legal-updates/european-court-overrules-dutch-data-protection-authority-a-purely-commercial-interest-can-constitute-a-lawful-basis-for-the-processing-of-personal); [Simmons & Simmons](https://www.simmons-simmons.com/en/publications/cm24w8v4x00uiuc6c21tsbdel/ecj-rules-on-commercial-interests-as-legitimate-interest)
- EDPB Guidelines 1/2024 on legitimate interest (adopted 8 Oct 2024, consultation to 20 Nov 2024): Recital 47 does not mean direct marketing is always a legitimate interest, and electronic marketing still needs ePrivacy consent where national law requires it. Legitimate interest alone does not cover it. — [Inside Privacy / Covington](https://www.insideprivacy.com/data-privacy/five-key-takeaways-from-recent-eu-developments-on-the-gdprs-legitimate-interests-legal-basis/); [Morgan Lewis](https://www.morganlewis.com/de/blogs/sourcingatmorganlewis/2024/10/gdpr-when-can-data-controllers-rely-on-legitimate-interests-for-data-processing-new-guidelines-from-the-edpb)
- Apollo: noyb complained about Apollo and RocketReach to Luxembourg's CNPD. The CNPD dismissed the complaint because the controllers had no EU representative, without a material investigation. noyb appealed, and the outcome was not found. — [noyb PDF](https://noyb.eu/sites/default/files/2021-01/PR%20-%20%20REDACTED%20APOLLO%20EN.pdf)
- Enforcement hits the buyer: the Italian Garante fined a company EUR 1,500 (14 May 2026) for email marketing campaigns using personal data acquired through Apollo.io. The fine targeted the customer, not Apollo. — [Enforcement Tracker ETid-3218](https://www.enforcementtracker.com/ETid-3218)
- Apollo states it processes its business contact database on legitimate interests and permanently removes people who ask to be removed. — [Apollo GDPR overview](https://knowledge.apollo.io/hc/en-us/articles/4409141087757-General-Data-Protection-Regulation%E2%80%91GDPR%E2%80%91Overview); [Apollo privacy](https://www.apollo.io/privacy-policy)
- UK GDPR applies to B2B marketing whenever personal data is processed. — [ICO B2B marketing (search extract)](https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/business-to-business-marketing/)

### Inferences
- Controller roles: if Layveo pulls data from vendors, stores or caches it, decides what fields to show and sells it under its own brand, Layveo is very likely an independent controller (with the vendor as a separate controller), not a processor. Each Layveo customer who picks contacts and emails them is a controller for its own outreach. When Layveo runs campaigns for an agency client, it is likely the client's processor for sending, so it needs an Art. 28 DPA with each client. Joint controllership (Art. 26) is possible if Layveo and the customer jointly decide purposes. [LAWYER] to confirm the role map per product flow.
- Article 14: as a controller receiving data indirectly, Layveo must give an Art. 14 notice within a reasonable period and at the latest at first communication (1 month max). The practical approach most B2B brokers use is a public "data subject notice" plus a short notice in the first email. The Bisnode case shows the "disproportionate effort" exemption is risky to rely on for business people, especially sole traders. Kaspr shows notices must be in the recipient's language.
- Legitimate interest needs a documented Legitimate Interest Assessment (LIA) per use case (database resale and outreach are different purposes). The balancing is weaker for data the person hid (e.g., masked LinkedIn contact details), personal emails, and mobile numbers.
- Regulators go after both brokers and buyers. Layveo carries both risks: as reseller (Kaspr/Clearview-type) and as the sender (Garante-type).
- UK GDPR max fines: GBP 17.5m or 4% turnover. EU GDPR: EUR 20m or 4%. (Standard figures, consistent with the PECR uplift below.)

### Gaps
- No public final GDPR decision against Apollo, ZoomInfo, Lusha, RocketReach or similar US-based databases was found. The noyb/Luxembourg appeal outcome is unknown.
- ICO-specific enforcement against UK B2B data brokers was not located in this session (ico.org.uk blocked for direct fetch).
- Whether EDPB Guidelines 1/2024 were finalised after consultation, and with what changes, was not confirmed.

## 2. Cold email rules: UK PECR, EU ePrivacy, US CAN-SPAM, Canada CASL, Australia Spam Act

### Takeaway
UK: cold B2B email to corporate subscribers (Ltd, LLP, PLC, public bodies) does not need PECR consent, but sole traders and some partnerships need consent, and UK GDPR still applies. The Data (Use and Access) Act 2025 raised PECR fines from GBP 500k to GBP 17.5m or 4% of turnover. EU: rules differ by member state (some need consent even for B2B). US: opt-out regime. Canada and Australia: narrow "conspicuous publication" exceptions only.

### Cited Findings
- UK PECR: corporate subscribers (bodies with separate legal status, such as companies and LLPs) do not need consent for marketing emails/texts. Sole traders and some partnerships are individual subscribers and need consent (or soft opt-in). — [ICO B2B marketing](https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/business-to-business-marketing/)
- The Data (Use and Access) Act 2025 got Royal Assent on 19 June 2025. It added the DPA definition of direct marketing into PECR. The ICO's direct marketing guidance is "under review" because of the Act. — [ICO B2B page (search extract)](https://ico.org.uk/for-organisations/direct-marketing-and-privacy-and-electronic-communications/business-to-business-marketing/)
- DUAA gives the ICO power to fine PECR breaches up to GBP 17.5m or 4% of global turnover (previously GBP 500,000). The ICO says it will use the powers "for the most serious cases". — [ICO one-year blog, June 2026](https://ico.org.uk/about-the-ico/media-centre/news-and-blogs/2026/06/one-year-on-marking-the-12-month-commencement-of-the-data-use-and-access-act/); [Reed Smith](https://www.reedsmith.com/our-insights/blogs/technology-law-dispatch/102lu0t/uk-enacts-data-use-and-access-act-2025/). Commencement date conflict: HSF Kramer says the higher-fine provisions came into force 5 Feb 2026. — [HSF Kramer](https://www.hsfkramer.com/en_US/notes/data/2026-posts/uk-data-protection-and-privacy-reform-goes-live-what-you-need-to-know); [Mayer Brown](https://www.mayerbrown.com/en/insights/publications/2025/06/the-data-use-and-access-act-pecr-reform-rules-relating-to-electronic-marketing-and-cookies-in-the-uk)
- EU: EDPB says electronic marketing still needs consent under the ePrivacy Directive where it applies, and legitimate interest alone does not cover it. — [Inside Privacy](https://www.insideprivacy.com/data-privacy/five-key-takeaways-from-recent-eu-developments-on-the-gdprs-legitimate-interests-legal-basis/)
- US CAN-SPAM: penalties are assessed per non-compliant email. Vendor sources cite USD 53,088 per email after the January 2025 inflation adjustment. Not verified against the Federal Register table, and a January 2026 adjustment may have raised it. — [Federal Register Jan 2025 adjustment](https://www.federalregister.gov/documents/2025/01/17/2025-01361/adjustments-to-civil-penalty-amounts); [Prospeo (vendor)](https://prospeo.io/s/can-spam-penalties-per-email)
- Canada CASL: "conspicuous publication" implied consent applies only if the message is relevant to the recipient's business role and the published address has no "no CEMs" statement. The CRTC (Blackstone decision) set a higher bar than mere public availability. The sender bears the burden of proving consent. — [CRTC implied consent guidance](https://crtc.gc.ca/eng/com500/guide.htm); [Bennett Jones](https://bennettjones.com/Blogs-Section/CRTC-Assesses-Conspicuous-Publication-Basis-of-Implied-Consent-in-CASL-Enforcement-Decision?sc_lang=en)
- Australia Spam Act 2003: consent cannot be inferred merely from publication of an address. The separate conspicuous-publication exception requires relevance to the recipient's work. Oneflare paid AUD 75,600 for breaches. The sender must prove consent. — [ACMA](https://www.acma.gov.au/avoid-sending-spam); [LegalVision on Oneflare](https://legalvision.com.au/oneflare-spam-act-lessons-for-business-owners)

### Inferences
- Layveo needs a per-country send policy enforced in the product: UK corporate = allowed with opt-out and identification; UK sole traders/partnerships = block or require consent; EU = country rules table (Germany, for example, is widely regarded as consent-based even for B2B) [LAWYER for the EU country matrix]; US = CAN-SPAM (accurate headers, non-deceptive subject, physical postal address, working opt-out honoured within 10 business days); Canada/Australia = only role-relevant messages to conspicuously published addresses, with evidence kept, or exclude.
- Because CAN-SPAM liability attaches to both the "sender" (whose product is advertised) and anyone who "initiates" the email, Layveo as campaign operator shares liability with its customers.
- A sole-trader detector (company type from registries, e.g., Companies House) is a material control for UK sending.

### Gaps
- The current ICO B2B guidance text after DUAA and its exact wording could not be fetched.
- Exact current CAN-SPAM per-email penalty (2026 adjustment) not verified.
- A member-state-by-member-state EU B2B email consent table was not compiled in this session.

## 3. US state data broker laws and CCPA B2B status

### Takeaway
Reselling B2B contact data about people Layveo has no direct relationship with very likely makes Layveo a "data broker" in California, Texas, Vermont and Oregon. The major vendors (e.g., Apollo) register in all four. California's DROP has been live since 1 August 2026 with USD 200/day per unprocessed deletion request, and the first enforcement came in August 2026. The CCPA B2B exemption expired on 1 January 2023.

### Cited Findings
- CCPA's B2B and employee exemptions expired 1 January 2023. A bill to extend them to 2025 was not enacted. Business contacts now have rights to access, deletion, correction and opt-out. — [Holland & Knight](https://hklaw.com/en/insights/publications/2022/12/california-employee-data-exemption-expires-on-january-1); [Katten](https://katten.com/insights/advisories/california-consumer-privacy-acts-employee-and-b2b-exemptions-to-expire-on-january-1-2023); [Troutman](https://www.troutman.com/insights/californias-looming-privacy-deadline-for-personnel-and-b2b-data/)
- California Delete Act / DROP: from 1 Aug 2026, data brokers must access DROP at least every 45 days to retrieve and process deletion requests. — [CalPrivacy DROP for data brokers](https://privacy.ca.gov/drop-for-data-brokers/); [IAPP](https://iapp.org/news/a/navigating-drop-compliance-after-1-aug)
- Sources conflict on the deletion deadline (45 days in CalPrivacy's explainer vs 90 days on the consumer page and in TechCrunch). — [CalPrivacy explainer](https://privacy.ca.gov/2026/07/drop-data-broker-deletions-how-do-they-work/); [DROP consumer page](https://privacy.ca.gov/drop/)
- Penalty: USD 200 per day per deletion request not complied with, plus costs. — [CalPrivacy data brokers](https://privacy.ca.gov/data-brokers); Delete Act regulations approved 13 Nov 2025 — [CPPA](https://cppa.ca.gov/announcements/2025/20251113.html)
- More than 500,000 Californians had submitted DROP requests by 25 Aug 2026 (per EPIC). — [EPIC](https://epic.org/?p=48000)
- First Delete Act enforcement: LocateSmarter (Iowa broker), announced 13 Aug 2026 under both CCPA and Delete Act. — [Governor of California](https://www.gov.ca.gov/2026/08/13/icymi-california-takes-historic-action-against-data-brokers/)
- Texas's definition is broad: it covers businesses that collect or process personal data they did not collect directly, with no sale required and no listed carve-out for business contact data. Vermont and Oregon are somewhat narrower (knowingly collect and sell/license brokered data) and have no minimum thresholds. California, Texas and Oregon exclude FCRA/GLBA entities, Vermont does not. — [CA Lawyers Association comparison](https://calawyers.org/privacy-law/data-broker-regulation-framework-a-comparative-analysis-of-california-texas-vermont-and-oregon/); [NatLaw Review](https://natlawreview.com/article/inadvertent-classification-your-b2b-enterprise-data-broker)
- Apollo states it is a registered data broker in California, Oregon, Texas and Vermont. — [Apollo privacy policy](https://www.apollo.io/privacy-policy)
- Advocacy groups (EFF / Privacy Rights Clearinghouse, June 2025) sent letters to the four states flagging hundreds of unregistered brokers. — [EFF](https://www.eff.org/deeplinks/2025/06/why-are-hundreds-data-brokers-not-registering-states)
- Apollo faces an Illinois proposed class action (Hartz v. Zenleads, 2023) over use of residents' data without consent (right of publicity, not GDPR). — [ClassAction.org](https://classaction.org/news/apollo.io-profited-from-illinois-residents-personal-data-without-consent-class-action-says)

### Inferences
- If Layveo sells or licenses contact data about US residents to its customers, it should plan to register in California, Texas, Vermont and Oregon (annual fees and filings), and build a DROP integration before onboarding Californian records. Being "just a reseller" of an upstream broker does not obviously exempt it, since Layveo itself sells data it did not collect directly. [LAWYER]
- Because DROP deletions apply to Layveo's own copy, caching vendor data is a liability. A pass-through architecture (query vendor at request time, store only what the customer exports, with expiry) reduces DROP scope, but anything retained must be matched and deleted.
- CCPA notice-at-collection and consumer-rights handling (access/delete/opt-out of sale) apply to business contacts in Layveo's dataset if Layveo meets CCPA thresholds.

### Gaps
- Whether Vermont and Oregon statutes carve out business contact data specifically was not confirmed from statute text.
- Whether a pure API pass-through reseller (no storage) falls within each state definition was not confirmed. Needs counsel.
- Other states with broker-related rules (e.g., New Jersey, Connecticut amendments mentioned in [DataGrail](https://www.datagrail.io/blog/data-privacy/data-broker-compliance/)) were not researched.

## 4. LinkedIn scraping legality and LinkedIn-derived provider risk

### Takeaway
hiQ "won" on the CFAA public-data point but ultimately lost on contract: it ended with a USD 500,000 consent judgment and a permanent injunction (Dec 2022). LinkedIn sued Proxycurl in January 2025 and Proxycurl shut down in July 2025. Vendors whose data is scraped from LinkedIn carry supply-chain risk (sudden shutdown) and GDPR risk (Kaspr).

### Cited Findings
- hiQ v. LinkedIn: the district court granted LinkedIn summary judgment that hiQ breached LinkedIn's User Agreement through automated scraping and through using crowdsourced workers to create fake profiles. — [Morgan Lewis](https://www.morganlewis.com/blogs/sourcingatmorganlewis/2022/12/linkedin-v-hiq-landmark-data-scraping-suit-provides-guidance-to-data-scrapers-and-web-operators)
- Consent judgment: stipulation filed 6 Dec 2022, order 8 Dec 2022. It included a USD 500,000 judgment against hiQ, liability under trespass to chattels and misappropriation, and a permanent injunction. The stipulation has no precedential value. — [ZwillGen](https://www.zwillgen.com/alternative-data/hiq-v-linkedin-wrapped-up-web-scraping-lessons-learned/); [NatLaw Review](https://natlawreview.com/article/linkedin-s-data-scraping-battle-hiq-labs-ends-proposed-judgment)
- LinkedIn sued Proxycurl in January 2025 alleging creation of hundreds of thousands of fake accounts and scraping millions of profiles. — [LinkedIn newsroom](https://news.linkedin.com/2025/linkedin-takes-legal-action-to-defend-member-privacy)
- Proxycurl shut down on 4 July 2025. Its founder said there was no point fighting, citing unrecoverable legal costs, and the shutdown complied with a settlement. LinkedIn announced it resolved the case. — [Nubela "Goodbye Proxycurl"](https://nubela.co/blog/goodbye-proxycurl/); [LinkedIn newsroom](https://news.linkedin.com/2025/LinkedInWinsLegalBattleToProtectMemberData); [Social Media Today](https://www.socialmediatoday.com/news/linkedin-wins-legal-case-data-scrapers-proxycurl/756101/)
- LinkedIn filed a further suit against ProAPIs in October 2025. — [Bloomberg Law](https://news.bloomberglaw.com/artificial-intelligence/linkedins-war-against-bot-scrapers-ramps-up-as-ai-gets-smarter)
- Kaspr (a LinkedIn Chrome-extension tool) was fined partly for harvesting contact details users had restricted on LinkedIn. — [CNIL](https://www.cnil.fr/en/data-scraping-kaspr-fined-eu240000)

### Inferences
- Direct LinkedIn exposure is mainly the scraper's (contract, trespass, fake accounts). Layveo's exposure as a downstream buyer is (a) continuity: the vendor can vanish overnight like Proxycurl, breaking a white-labelled product, and (b) GDPR: unlawfully collected data stays unlawful in Layveo's hands (Clearview warning to users, Garante fine on an Apollo customer).
- Prefer vendors that state their sources (contributor networks, public web, licensed data) and contractually warrant they do not scrape logged-in LinkedIn pages or use fake accounts. Avoid storing or displaying LinkedIn-native content (profile text, photos) under Layveo's brand. Store a LinkedIn URL as an identifier at most. [LAWYER] on whether even URL fields are acceptable.
- Keep at least two vendors per data type so a shutdown is survivable.

### Gaps
- The terms of the Proxycurl settlement (e.g., whether customers' retained data had to be deleted) were not found.
- No case found where LinkedIn sued a downstream customer of a scraping vendor.

## 5. Contractual risk with vendors: resale bans, indemnities, what to require

### Takeaway
Standard self-serve API terms of major vendors are generally "internal business use only". White-label resale needs a separate reseller/OEM agreement. Using a normal API plan to power Layveo's customer-facing product is likely a breach that could get keys cut off and create damages claims.

### Cited Findings
- Apollo has a dedicated Data/API Reseller Program, with a reseller agreement provided on request. — [Apollo API Reseller](https://www.apollo.io/partners/api-reseller?contact=true)
- Apollo's own content says powering a customer-facing product, sharing data with customers, or reselling data requires a separate agreement with custom pricing. — [Apollo insights](https://www.apollo.io/insights/how-can-i-use-the-apollo-api-as-a-data-source-for-my-own-application)
- A third-party blog quotes Apollo API Terms as a non-exclusive, non-transferable, revocable license for internal business purposes only, and a reviewer summary says the ToS restrict reselling, distributing or sublicensing the database. Unverified against Apollo's live text (apollo.io not fetchable here). — [Explorium](https://www.explorium.ai/blog/data-for-gtm/b2b-data-api-resale-rights-licensing-what-product-builders-need-to-know-now-in-2026.md); [Apollo API terms](https://www.apollo.io/terms/api)
- Apollo publishes a DPA (last updated 4 Nov 2025). — [Apollo DPA](https://apollo.io/dpa)

### Inferences
Vendor checklist (require in writing before integrating any provider):
- Explicit right to resell / sublicense / display under Layveo's brand (OEM or reseller agreement), including to agencies' end clients, with territory and field limits stated.
- Data protection terms fitting the true role (controller-to-controller data sharing agreement for resale; Art. 28 DPA only if the vendor processes on Layveo's behalf). International transfer mechanism (EU SCCs / UK IDTA or addendum, or EU-US DPF certification).
- Warranties: lawful collection, no use of fake accounts or circumvention of access controls, no logged-in LinkedIn scraping, Art. 14 notices given or a disclosed position on them, LIA performed, data-broker registrations held in CA/TX/VT/OR.
- Source and freshness metadata per record (source type, collection date) so Layveo can answer "where did you get my data?" (Art. 15(1)(g)).
- Opt-out / deletion sync: vendor pushes suppression and deletion events (including DROP deletions) to Layveo via API/webhook, and accepts Layveo's suppression pushes.
- Indemnity from vendor for third-party claims and regulatory fines arising from unlawful sourcing, with a liability cap that is meaningful relative to GDPR exposure, plus insurance evidence.
- Audit/information rights, breach notification within 24-72 hours, termination assistance and a data deletion certificate on exit.
- Layveo's own customer terms must flow these down: acceptable use (no consumer marketing, no sensitive data, no sole-trader UK email without consent), customer warranties and indemnity for their campaigns, ban on resale by customers, and retention limits. [LAWYER] to draft.

### Gaps
- Resale/OEM terms of other candidate vendors (ZoomInfo, Lusha, People Data Labs, Hunter, Snov, etc.) were not reviewed in this session.
- Apollo's live API terms text could not be verified directly.

## 6. Practical controls checklist (pre-launch)

### Takeaway
The enforcement record (Kaspr: transparency, retention, hidden data; Bisnode: Art. 14; Garante: buyer liability; DROP: deletion SLAs) maps directly to a set of product controls Layveo can build before launch.

### Cited Findings
- Retention: Kaspr's 5-year retention from each update was found excessive. — [CNIL](https://www.cnil.fr/en/data-scraping-kaspr-fined-eu240000)
- Transparency in the recipient's language. — [CNIL](https://www.cnil.fr/en/data-scraping-kaspr-fined-eu240000)
- Deletion requests: DROP processing every 45 days, USD 200/day per missed request. — [CalPrivacy](https://privacy.ca.gov/drop-for-data-brokers/); [CalPrivacy data brokers](https://privacy.ca.gov/data-brokers)
- Burden of proof of consent rests on the sender in Canada and Australia. — [CRTC](https://crtc.gc.ca/eng/com500/guide.htm); [ACMA](https://www.acma.gov.au/avoid-sending-spam)
- Vendors like Apollo permanently remove people on request, so suppression must propagate across systems. — [Apollo GDPR overview](https://knowledge.apollo.io/hc/en-us/articles/4409141087757-General-Data-Protection-Regulation%E2%80%91GDPR%E2%80%91Overview)

### Inferences
Checklist (build into the admin panel and campaign engine):
1. Global suppression list across all tenants and vendors (email, domain, hashed identifiers). Any opt-out, bounce-complaint, DSAR erasure, vendor deletion or DROP deletion suppresses the person everywhere and prevents re-import from any vendor.
2. Unsubscribe: one-click unsubscribe link plus reply-based opt-out detection. Process immediately (CAN-SPAM's outer limit is 10 business days). Identify the sender and include a postal address in every email.
3. Send-eligibility rules engine by recipient country and entity type (UK corporate vs sole trader, EU per-country, CA/AU role-relevance flag). Block personal webmail domains for B2B campaigns by default.
4. Source logging per record: vendor, vendor record ID, retrieval date, original source type, lawful basis and LIA reference, which tenant accessed it. Needed for Art. 14/15 answers and DROP matching.
5. Art. 14 notice: public privacy notice for prospects (in relevant languages) and a short notice line + link in first-touch emails, sent within one month of acquisition.
6. Retention: short default (e.g., delete or re-verify unused records after a fixed window; purge unengaged prospects). Re-pull from vendor rather than holding a stale copy. Set and document the periods. [LAWYER]
7. DSAR workflow: intake form + email, identity check, search across Layveo store and logs, response within 1 month (GDPR) / 45 days (CCPA), and forward to the upstream vendor.
8. Data minimisation in resale: no personal emails, home addresses, or personal mobiles for EU/UK people unless there is a clear basis. No sensitive data. No data the person had hidden on the source platform.
9. Registrations and paperwork: ICO fee registration; data broker registration in CA/TX/VT/OR; DROP integration before 45-day cycle; EU representative (Art. 27) if Layveo has no EU establishment but targets EU people (Apollo's Luxembourg case turned on lack of one); UK representative if Layveo is non-UK; records of processing (Art. 30); DPIA for large-scale profiling-type resale.
10. Sending-domain reputation: separate sending domains per tenant (do not let one customer burn Layveo's domain), SPF/DKIM/DMARC, warm-up, volume caps, bounce and complaint thresholds that auto-pause campaigns, email verification before sending. (Operational good practice; Gmail/Yahoo bulk-sender requirements not researched in this session.)
11. Customer contract and onboarding: KYC on tenants, acceptable use policy, flow-down warranties, audit log of who exported what, ability to suspend abusive tenants.
12. Insurance: cyber/privacy liability and tech E&O covering regulatory fines where insurable. [LAWYER/broker]

Risk map summary (for the report writer):
- High: reselling without a vendor resale/OEM licence (contract breach, cutoff); US data broker registration and DROP non-compliance (USD 200/day/request); sending to UK sole traders / consent-only EU countries without consent; LinkedIn-scraped data from vendors (shutdown + GDPR unlawful collection).
- Medium: Art. 14 notice gaps; excessive retention; DSAR/opt-out failures across vendor copies; CAN-SPAM per-email penalties shared with customers.
- Lower but real: Canada/Australia sends without role relevance; Illinois-style right-of-publicity class actions over using people's names in a commercial product.

### Gaps
- Gmail/Yahoo/Microsoft 2024-2025 bulk-sender requirements (one-click unsubscribe, spam-rate thresholds) were not researched here.
- No authoritative source found for a "safe" retention period for B2B prospect data. Regulators decide case by case.
- Insurance market availability for regulatory fines not researched.
