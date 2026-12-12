# gtm-engine: Phase 1, context and copy co-pilot

Phase 1 of the autonomous outbound system. Four agents take a client from an intake form to an approved, critic-checked cold email sequence. People approve at two gates. Lists, sending, replies and booking are Phases 2-4.

```
intake.yaml + inputs/ + website
        │
        ▼
 Intake Analyst ──► business brain ──[G1 approve]
        │
        ▼
 ICP Strategist ──► general ICP ─────[G1 approve]
        │
 brief.yaml ──► ICP Strategist ──► campaign ICP ──[G1 approve]
        │
        ▼
 Copywriter ⇄ Copy Critic (up to 3 rounds) ──► sequence ──[G2 approve]
```

| Agent | Instructions | Output |
| --- | --- | --- |
| Intake Analyst (+ web researcher) | `gtm/skills/intake_research.md`, `gtm/skills/intake_analyst.md` | `BusinessBrain` |
| ICP Strategist | `gtm/skills/icp_strategist.md` | `GeneralICP`, `CampaignICP` |
| Copywriter | `gtm/skills/copywriter.md` | `Sequence` (2 variants × 3-4 steps) |
| Copy Critic | `gtm/skills/copy_critic.md` + `gtm/checks.py` | `Critique` and a pass/fail verdict |

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

Credentials: on your own machine, `ant auth login` (Claude Console sign-in), or set `ANTHROPIC_API_KEY`. The client picks up either automatically.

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

## How quality is enforced

- **Claims trace to proof.** The business brain gives every usable proof point an id (P1, P2...). Each email lists its factual claims with the proof id behind them. Unknown ids, unnameable customers and forbidden claims are blocked in code (`gtm/checks.py`), not just by the prompt.
- **No guessing.** Agents write gaps into `open_questions` instead of inventing facts; these show up in `gtm show` for the account lead to resolve with the client.
- **Two layers of review.** The model critic scores relevance, specificity, clarity, CTA and tone (1-5). Code checks length, links in step 1, fake "Re:" subjects, spam and AI-sounding phrases, undefined `{{variables}}` and CTA type. A sequence passes only with no blocking issues and an average of at least 4.0 per email. Otherwise the copywriter revises, up to 2 times, and the result is saved either way with the reasons.
- **Approval is per version.** Saving a new version clears its approval, so nothing downstream runs on an unreviewed edit.

## Model settings

- Every agent uses `claude-opus-5-5` with adaptive thinking and `effort: high` (`gtm/config.py`; override the model with `GTM_MODEL`).
- Requests opt into server-side refusal fallbacks (`fallbacks: "default"`): if a safety classifier declines a request, the API retries it on a fallback model in the same call. Remove `fallbacks`/`betas` in `gtm/llm.py` to turn this off.
- Website research uses Anthropic's server-side web search and web fetch tools; `gtm intake --no-research` skips it.
- Agent instructions are sent as a cacheable system prompt.

## Storage

Documents are versioned JSON under `data/clients/<client>/` (git-ignored: it holds client data). `status.json` records approvals. YuRocket stays the system of record: after approval, push the brain, ICPs and sequence to the client's YuRocket profile and Copy Studio (from Claude Code via the YuRocket connector). A direct sync is planned for Phase 2.

## Tests

```bash
.venv/bin/pytest -q
```

The tests run offline: a fake model drives the full pipeline with its gates and revision loop, and a mocked HTTP transport checks the exact request sent to the Claude API (model, thinking, effort, strict schemas, fallbacks, caching, `pause_turn` handling).

## Phase 1 exit criterion

Account leads approve 80% of generated strategy and copy with only light edits. Track it per client: count versions approved as generated vs. edited first.
