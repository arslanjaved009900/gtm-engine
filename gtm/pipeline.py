"""Phase 1 pipeline: each step reads approved upstream documents and saves a new draft.

Gates:
  G1  brain and general ICP must be approved before any campaign ICP;
      the campaign ICP must be approved before copy is written.
  G2  the sequence is saved as a draft; a person approves it before launch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from gtm.agents.copywriter import write_sequence
from gtm.agents.critic import Verdict, critique_sequence, judge
from gtm.agents.icp import build_campaign_icp, build_general_icp
from gtm.agents.intake import build_brain, research_website
from gtm.config import Settings
from gtm.llm import LLM
from gtm.schemas import BusinessBrain, CampaignBrief, CampaignICP, GeneralICP, Sequence
from gtm.store import ClientStore

log = logging.getLogger(__name__)


@dataclass
class CopyResult:
    sequence_version: int
    critique_version: int
    rounds: int
    verdict: Verdict


class Pipeline:
    def __init__(self, store: ClientStore, llm: LLM, settings: Settings):
        self.store, self.llm, self.settings = store, llm, settings

    def intake(self, research: bool = True) -> int:
        intake = self.store.read_intake()
        notes = research_website(self.llm, self.settings, intake) if research else ""
        if notes:
            (self.store.dir / "inputs").mkdir(parents=True, exist_ok=True)
            (self.store.dir / "inputs" / "_website_research.md").write_text(notes)
        documents = [(n, t) for n, t in self.store.read_inputs() if n != "_website_research.md"]
        brain = build_brain(self.llm, self.settings, intake, documents, notes)
        return self.store.save("brain", brain)

    def general_icp(self) -> int:
        self.store.require_approved("brain", gate="G1")
        brain = self.store.load("brain", BusinessBrain)
        icp = build_general_icp(self.llm, self.settings, brain, self.store.read_intake())
        return self.store.save("general_icp", icp)

    def campaign_icp(self, campaign: str) -> int:
        self.store.require_approved("brain", gate="G1")
        self.store.require_approved("general_icp", gate="G1")
        brief = CampaignBrief.model_validate(self.store.read_brief(campaign))
        icp = build_campaign_icp(self.llm, self.settings, self.store.load("brain", BusinessBrain),
                                 self.store.load("general_icp", GeneralICP), brief)
        return self.store.save("campaign_icp", icp, campaign=campaign)

    def write_copy(self, campaign: str) -> CopyResult:
        self.store.require_approved("brain", gate="G1")
        self.store.require_approved("campaign_icp", campaign, gate="G1")
        brain = self.store.load("brain", BusinessBrain)
        cicp = self.store.load("campaign_icp", CampaignICP, campaign=campaign)
        brief = CampaignBrief.model_validate(self.store.read_brief(campaign))

        seq: Sequence | None = None
        critique = None
        rounds = 0
        for rounds in range(1, self.settings.max_revision_rounds + 2):
            seq = write_sequence(self.llm, self.settings, brain, cicp, brief, previous=seq, critique=critique)
            critique = critique_sequence(self.llm, self.settings, seq, brain, cicp, brief)
            verdict = judge(critique, self.settings)
            log.info("Copy round %d: %s", rounds, "pass" if verdict.passed else "; ".join(verdict.reasons))
            if verdict.passed:
                break
        seq_v = self.store.save("sequence", seq, campaign=campaign)
        crit_v = self.store.save("critique", critique, campaign=campaign)
        return CopyResult(seq_v, crit_v, rounds, verdict)
