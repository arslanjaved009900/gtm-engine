"""Team chat: people talk to the agents, and the agents report back, on the GTM Engine page.

Two files, so the page and a running job never overwrite each other's writes:

  chat/inbox.jsonl    written only by the page: messages from signed-in team members, and confirmations
  chat/outbox.jsonl   written only by the engine: the agents' answers, acknowledgements and escalations
  chat/handled.json   the inbox ids the engine has dealt with

Each autopilot run starts by reading new inbox messages. A cheap model routes each one (which agent,
which campaign, what is wanted); then:

  instruction  saved where the agent reads it: planning guidance for the strategist, a rewrite of a
               campaign's target or emails with the person's words as feedback, or a note for the
               strategist when the agent cannot change from chat
  question     answered by the agent from the client's data (campaigns, funnels, spend, learnings)
  action       pause or resume: the agent proposes it, and it happens only after a person confirms it;
               go: agents set to manual (or all campaign work while the autopilot is off) do their next
               step on this run
  chat         a short reply on how to use the chat

Agents also post escalations (a stop, a spending limit, work waiting for a person) from templates, at no
cost. Text from prospects' replies or websites never reaches this desk: only the inbox, which only
signed-in team members can write to.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import TYPE_CHECKING

from gtm.agents.base import block, skill
from gtm.leads import LeadStore, jsonl_lines, now
from gtm.leadpool import funnel
from gtm.operator import LaunchRecord
from gtm.schemas import ChatAnswer, ChatRoute

if TYPE_CHECKING:
    from gtm.autopilot import Autopilot

log = logging.getLogger(__name__)

INBOX, OUTBOX, HANDLED = "chat/inbox.jsonl", "chat/outbox.jsonl", "chat/handled.json"
MAX_OUTBOX = 400          # messages kept in the outbox
MAX_PER_RUN = 10          # inbox messages handled per run; the rest wait for the next one
TARGET_AGENTS = {"icp", "list_builder", "qualifier", "researcher"}   # their work follows the campaign target
COPY_AGENTS = {"copywriter", "critic", "personalizer"}
NAMES = {"strategist": "Strategist", "icp": "ICP Strategist", "reviewer": "Reviewer",
         "list_builder": "List Builder", "qualifier": "Qualifier", "copywriter": "Copywriter",
         "critic": "Copy Critic", "researcher": "Researcher", "personalizer": "Personalizer",
         "operator": "Operator", "guardian": "Guardian", "reply_handler": "Reply Handler",
         "analyst": "Analyst", "autopilot": "Autopilot", "team": "Team"}
EST_COPY_USD, EST_TARGET_USD = 1.20, 0.40


def _lines(store, path: str) -> list[dict]:
    f = store.dir / path
    if not f.exists():
        return []
    out = []
    for line in jsonl_lines(f.read_text()):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def outbox(store) -> list[dict]:
    return _lines(store, OUTBOX)


def post(store, frm: str, text: str, *, to: str = "", campaign: str = "", kind: str = "agent",
         reply_to: str = "", action: dict | None = None, dedupe: bool = False) -> dict | None:
    """Add an agent's message to the outbox. With `dedupe`, skip it if the same agent said the same
    thing about the same campaign recently (escalations repeat every hourly run otherwise)."""
    old = outbox(store)
    if dedupe and any(m.get("from") == frm and m.get("text") == text and m.get("campaign", "") == campaign
                      for m in old[-40:]):
        return None
    msg = {"id": f"o-{uuid.uuid4().hex[:12]}", "at": now(), "from": frm, "to": to, "campaign": campaign,
           "kind": kind, "text": text, "reply_to": reply_to}
    if action:
        msg["action"] = action
    path = store.dir / OUTBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = [*old, msg][-MAX_OUTBOX:]
    path.write_text("".join(json.dumps(m) + "\n" for m in keep))
    return msg


def _handled(store) -> list[str]:
    f = store.dir / HANDLED
    try:
        data = json.loads(f.read_text()) if f.exists() else []
    except ValueError:
        data = []
    return [x for x in data if isinstance(x, str)]


def _mark(store, ids: list[str]) -> None:
    f = store.dir / HANDLED
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps([*_handled(store), *ids][-1000:]))


def pending(store) -> list[dict]:
    done = set(_handled(store))
    msgs = [m for m in _lines(store, INBOX) if m.get("id") and m["id"] not in done
            and (m.get("kind") == "confirm" or str(m.get("text", "")).strip())]
    return sorted(msgs, key=lambda m: str(m.get("at", "")))[:MAX_PER_RUN]


class ChatDesk:
    """Reads new team messages at the start of a run and acts on them through the autopilot."""

    def __init__(self, ap: "Autopilot"):
        self.ap, self.store = ap, ap.store

    def run(self) -> int:
        msgs = pending(self.store)
        done = []
        for m in msgs:
            try:
                if m.get("kind") == "confirm":
                    self.confirm(m)
                else:
                    self.handle(m)
            except Exception as exc:  # noqa: BLE001 - one message must not stop the run
                if "credit balance is too low" in str(exc):
                    raise
                log.exception("Chat message %s failed", m.get("id"))
                post(self.store, "autopilot", f"I could not act on that message ({type(exc).__name__}). "
                     "Try again, or say it another way.", to="you", reply_to=m["id"])
            done.append(m["id"])
        if done:
            _mark(self.store, done)
            self.ap.report.actions.append(f"answered {len(done)} chat message(s)")
        return len(done)

    # ------------------------------------------------------------------ routing
    def _campaigns(self) -> dict[str, str]:
        return {n: (self.store.read_brief(n) or {}).get("name", n) for n in self.ap.campaigns()}

    def route(self, m: dict) -> ChatRoute:
        camps = self._campaigns()
        prompt = "\n\n".join([
            block("campaigns", [{"slug": k, "name": v} for k, v in camps.items()]),
            block("mentioned_agent", m.get("to") or "none"),
            block("mentioned_campaign", m.get("campaign") or "none"),
            block("message", str(m.get("text", ""))[:2000]),
        ])
        r = self.ap.pipe.llm.structured(system=skill("chat_router"), prompt=prompt, schema=ChatRoute, effort="low")
        if m.get("to") in NAMES and m["to"] not in ("autopilot",):
            r.agent = m["to"]                                  # an explicit @mention wins
        if m.get("campaign"):
            r.campaign = m["campaign"]
        if r.campaign not in camps:
            r.campaign = ""
        return r

    def handle(self, m: dict) -> None:
        self.ap._check_budget(limits=False)
        r = self.route(m)
        agent = r.agent if r.agent != "team" else ("analyst" if r.intent == "question" else "strategist")
        reply = dict(reply_to=m["id"], to="you", campaign=r.campaign)
        if r.intent == "question":
            self.answer(agent, r, m, reply)
        elif r.intent == "action" and r.action in ("pause", "resume"):
            self.propose(r, m, reply)
        elif r.intent == "action" and r.action == "go":
            self.go(agent if r.agent != "team" else "team", r, reply)
        elif r.intent == "instruction":
            self.instruct(agent, r, m, reply)
        else:
            post(self.store, agent, "Hi! Mention one of us with @ to give an instruction or ask a question, for "
                 "example \"@Strategist skip fintech for now\" or \"@Analyst which campaign replies best?\"", **reply)

    # ------------------------------------------------------------------ instructions
    def instruct(self, agent: str, r: ChatRoute, m: dict, reply: dict) -> None:
        words = str(m.get("text", "")).strip()[:1000]
        who = m.get("by") or "the team"
        camp = r.campaign
        name = self._campaigns().get(camp, camp)
        live = bool(camp and LaunchRecord(self.store.dir / "campaigns" / camp).load().get("campaign_id"))
        if agent in TARGET_AGENTS | COPY_AGENTS and not camp:
            post(self.store, agent, "Which campaign is this for? Mention it by name and I'll apply it there. "
                 "For all future campaigns, tell @Strategist instead.", **reply)
            return
        if agent in TARGET_AGENTS | COPY_AGENTS and live:
            self._learning(f"From {who} about {name}: {words}")
            post(self.store, agent, f"{name} is already sending, so its emails and list stay as they are. I've "
                 "passed this to the Strategist for the next campaigns.", **reply)
            return
        if agent in TARGET_AGENTS:
            cs = self.ap._campaign(camp)
            cs.pending_target = words
            self.ap._put(camp, cs)
            post(self.store, "icp", f"I'll rewrite the target for {name} with this on this run (about "
                 f"${EST_TARGET_USD:.2f}). The Reviewer checks it again, and the next people found and scored "
                 "follow the new target.", **reply)
            return
        if agent in COPY_AGENTS:
            cs = self.ap._campaign(camp)
            cs.pending_copy = words
            self.ap._put(camp, cs)
            when = ("on this run" if self.store.versions("sequence", camp)
                    else "when they're written, once enough people fit")
            post(self.store, "copywriter", f"I'll {'rewrite' if self.store.versions('sequence', camp) else 'write'} "
                 f"the emails for {name} with this {when} (about ${EST_COPY_USD:.2f}). The Copy Critic and the "
                 "Reviewer check them again.", **reply)
            return
        if agent == "strategist" or agent in ("reviewer", "analyst"):
            guidance = [*self.ap.state.get("chat_guidance", []), words][-10:]
            self.ap.state["chat_guidance"] = guidance
            post(self.store, "strategist", "Noted. I'll plan every new campaign with this from now on. Existing "
                 "campaigns keep going; tell me if one should stop.", **reply)
            return
        # operator, guardian, reply_handler: their rules are settings and hard limits, not prompts
        self._learning(f"From {who}: {words}")
        post(self.store, agent, "Noted. My rules are fixed settings and safety limits, so I can't change them from "
             "chat; you can adjust them on the autopilot panel. I've passed this to the Strategist.", **reply)

    # ------------------------------------------------------------------ go ahead (manual work)
    def go(self, agent: str, r: ChatRoute, reply: dict) -> None:
        """A person tells agents to do their work now: the Strategist plans one campaign, or a campaign's
        agents take their next steps on this run (for agents set to manual, or while switched off)."""
        from gtm.autopilot import WORK_AGENTS
        camp = r.campaign
        name = self._campaigns().get(camp, camp)
        if agent == "strategist" or (agent == "team" and not camp):
            self.ap.plan_go = True
            self.ap.state["plan_go"] = True
            post(self.store, "strategist", "On it: I'll plan the next campaign on this run, then the team builds it "
                 "step by step as you tell us to go ahead.", **reply)
            return
        if agent not in WORK_AGENTS and agent != "team":
            post(self.store, agent, "I don't wait for a go-ahead: my mode is set on the Agent settings page.",
                 **reply)
            return
        if not camp:
            post(self.store, agent, "Which campaign should I go ahead with? Mention it by name.", **reply)
            return
        cs = self.ap._campaign(camp)
        who = [a for a in WORK_AGENTS if a != "strategist"] if agent == "team" else [agent]
        cs.go = sorted({*cs.go, *who})
        self.ap._put(camp, cs)
        post(self.store, "operator" if who == ["operator"] else (who[0] if len(who) == 1 else "strategist"),
             f"Going ahead with {name} on this run" + (" (every step it is ready for)." if len(who) > 1 else "."),
             **reply)

    def _learning(self, text: str) -> None:
        self.ap.state["learnings"] = [*self.ap.state.get("learnings", []), text[:400]][-30:]

    # ------------------------------------------------------------------ questions
    def context(self) -> dict:
        ap = self.ap
        led = ap._ledger()
        camps = []
        for n in ap.campaigns():
            cs = ap._campaign(n)
            camps.append({"slug": n, "name": (self.store.read_brief(n) or {}).get("name", n), "stage": cs.stage,
                          "waiting_for": cs.waiting_for, "stop_reason": cs.stop_reason, "segment_check": cs.scout,
                          "retired": cs.retired, "funnel": funnel(self.store.dir / "campaigns" / n),
                          "spent_usd": round(led["campaigns"].get(n, 0.0), 2),
                          "leads": LeadStore(self.store.dir / "campaigns" / n).counts()})
        return {"campaigns": camps, "spent_today_usd": round(ap.spent_today(), 2),
                "spent_this_month_usd": round(ap.spent_this_month(), 2),
                "limits": {"day": ap.cfg.max_usd_per_day, "month": ap.cfg.max_usd_per_month,
                           "campaign": ap.cfg.max_usd_per_campaign, "per_lead": ap.cfg.max_usd_per_lead},
                "learnings": ap.state.get("learnings", [])[-10:],
                "last_report": ap.state.get("last_report", {})}

    def answer(self, agent: str, r: ChatRoute, m: dict, reply: dict) -> None:
        ap = self.ap
        if ap.spent_today() >= ap.cfg.max_usd_per_day or ap.spent_this_month() >= ap.cfg.max_usd_per_month:
            post(self.store, agent, "I can't look into this right now: the spending limit is reached. Raise it "
                 "on the autopilot panel, or ask again after it resets.", **reply)
            return
        prompt = "\n\n".join([block("you_are", NAMES.get(agent, agent)), block("data", self.context()),
                              block("question", str(m.get("text", ""))[:2000])])
        a = ap.pipe.llm.structured(system=skill("chat_answer"), prompt=prompt, schema=ChatAnswer, effort="low")
        post(self.store, agent, a.answer.strip()[:1500], **reply)

    # ------------------------------------------------------------------ actions (confirmed by a person)
    def propose(self, r: ChatRoute, m: dict, reply: dict) -> None:
        camp, name = r.campaign, self._campaigns().get(r.campaign, r.campaign)
        rec = LaunchRecord(self.store.dir / "campaigns" / camp).load() if camp else {}
        if not rec.get("campaign_id"):
            post(self.store, "operator", "Which live campaign? I can only pause or resume one that is in Instantly."
                 if not camp else f"{name} isn't in Instantly yet, so there is nothing to {r.action}.", **reply)
            return
        verb = "Pause" if r.action == "pause" else "Resume"
        post(self.store, "operator", f"{verb} {name} in Instantly? Press Confirm and I'll do it on the next run.",
             kind="proposal", action={"type": r.action, "campaign": camp}, **reply)

    def confirm(self, m: dict) -> None:
        target = next((p for p in outbox(self.store) if p.get("id") == m.get("confirms")
                       and p.get("kind") == "proposal"), None)
        done = set(_handled(self.store))
        if target is None or f"{target['id']}:done" in done:
            return
        act, camp = target["action"]["type"], target["action"]["campaign"]
        rec = LaunchRecord(self.store.dir / "campaigns" / camp).load()
        sender = self.ap._sender()
        name = self._campaigns().get(camp, camp)
        if sender is None or not rec.get("campaign_id"):
            post(self.store, "operator", f"I couldn't {act} {name}: Instantly isn't connected.", to="you",
                 campaign=camp, reply_to=m["id"])
            return
        (sender.pause if act == "pause" else sender.activate)(rec["campaign_id"])
        self.ap._emit("campaign.paused" if act == "pause" else "campaign.activated", camp, by=m.get("by", ""),
                      via="chat")
        _mark(self.store, [f"{target['id']}:done"])
        post(self.store, "operator", f"Done: {name} is {'paused' if act == 'pause' else 'sending again'} in "
             f"Instantly (confirmed by {m.get('by') or 'the team'}).", to="you", campaign=camp, reply_to=m["id"])
