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

Threads: a message's `thread` is "team" (the team channel, where Nova, the chief of staff, answers and
hands work to the agents, who reply there too) or "dm:<agent>" (a direct conversation with one agent).
Answers go back to the same thread. Agents' own escalations carry no thread and show in the channel.

Agents also post escalations (a stop, a spending limit, work waiting for a person) from templates, at no
cost. Text from prospects' replies or websites never reaches this desk: only the inbox, which only
signed-in team members can write to.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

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
NAMES = {"strategist": "Strategist", "intake": "Intake Analyst", "icp": "ICP Strategist", "reviewer": "Reviewer",
         "list_builder": "List Builder", "qualifier": "Qualifier", "copywriter": "Copywriter",
         "critic": "Copy Critic", "researcher": "Researcher", "personalizer": "Personalizer",
         "operator": "Operator", "guardian": "Guardian", "reply_handler": "Reply Handler",
         "analyst": "Analyst", "autopilot": "Autopilot", "team": "Team", "nova": "Nova"}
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
         reply_to: str = "", action: dict | None = None, dedupe: bool = False, thread: str = "") -> dict | None:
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
    if thread:
        msg["thread"] = thread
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


def for_agent(m: dict, agent: str) -> bool:
    """A message addressed to one agent: an @mention of it, or a direct message to it."""
    return m.get("kind") != "confirm" and (m.get("to") == agent or str(m.get("thread") or "") == f"dm:{agent}")


def for_early(m: dict, store, icp_open: bool | None = None) -> bool:
    """A message handled at the start of every run, before the approval gate (Autopilot.intake_chat and icp_chat):
    any for the Intake Analyst, and those for the ICP Strategist while the general ideal customer is not approved
    (after that, the ICP Strategist's messages are about campaign targets and go the usual way)."""
    if for_agent(m, "intake"):
        return True
    if icp_open is None:
        icp_open = not store.is_approved("general_icp")
    return icp_open and for_agent(m, "icp")


def pending(store, early: bool | None = None) -> list[dict]:
    """New inbox messages, oldest first. `early`: True for only those handled before the approval gate
    (for_early), False for all the others."""
    done = set(_handled(store))
    icp_open = not store.is_approved("general_icp")
    msgs = [m for m in _lines(store, INBOX) if m.get("id") and m["id"] not in done
            and (m.get("kind") == "confirm" or str(m.get("text", "")).strip())
            and (early is None or for_early(m, store, icp_open) == early)]
    return sorted(msgs, key=lambda m: str(m.get("at", "")))[:MAX_PER_RUN]


CHAT_NOTES = "inputs/chat-notes.md"   # the engine's own file: the app overwrites inputs/notes.md
MAX_NOTE = 4000                       # characters kept from one chat note


def add_chat_notes(store, msgs: list[dict]) -> None:
    """Append the people's messages to inputs/chat-notes.md, which the Intake Analyst reads with the other
    inputs. Each note keeps when it was written and by whom."""
    path = store.dir / CHAT_NOTES
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(errors="replace") if path.exists() else "# Notes from the team chat\n"
    entries = []
    for m in msgs:
        when = str(m.get("at") or now())
        who = str(m.get("by") or "the team")
        entries.append(f"## {when}: {who}\n\n{str(m.get('text', '')).strip()[:MAX_NOTE]}\n")
    path.write_text(old.rstrip("\n") + "\n\n" + "\n".join(entries))



@dataclass(frozen=True)
class DocAgent:
    """An agent that writes one of the client's documents from the team chat's notes, before the approval gate."""
    doc: str                                  # the document it saves (store.save)
    method: str                               # the Pipeline method that writes it and returns the version
    step: str                                 # the Autopilot step (a key of AI_ONLY_STEPS)
    label: str                                # the document in words
    done: Callable[[int, int], str]           # the reply, from the version and the number of notes
    needs: tuple[str, str] | None = None      # (document that must be approved first, the reply until it is)


DOC_AGENTS = {
    "intake": DocAgent("brain", "intake", "intake_chat", "business profile",
                       lambda v, n: f"I've written version {v} of your business profile with your "
                                    f"note{'s' if n > 1 else ''}. Review and approve it in Knowledge base → "
                                    "Business profile."),
    "icp": DocAgent("general_icp", "general_icp", "icp_chat", "ideal customer",
                    lambda v, n: f"I've written version {v} of your ideal customer. Review and approve it in "
                                 "Knowledge base → Business profile.",
                    needs=("brain", "I'll write the ideal customer as soon as the business profile is approved. "
                                    "Approve it in Knowledge base → Business profile.")),
}

class ChatDesk:
    """Reads new team messages at the start of a run and acts on them through the autopilot."""

    def __init__(self, ap: "Autopilot"):
        self.ap, self.store = ap, ap.store
        self.keep: set[str] = set()       # messages left for the next run (the Intake Analyst retries them)

    def run(self) -> int:
        msgs = pending(self.store, early=False)     # the rest ran before the gate (Autopilot.intake_chat, icp_chat)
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
            if m["id"] not in self.keep:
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
        thread = str(m.get("thread") or "team")
        dm = thread[3:] if thread.startswith("dm:") and thread[3:] in NAMES else ""
        if dm and dm != "nova":
            m = {**m, "to": dm}                         # a direct message is for that agent alone
        r = self.route(m)
        if r.agent == "intake":                      # routed to the Intake Analyst from the team channel
            self.doc_notes("intake", [{**m, "thread": thread}])
            return
        agent = r.agent if r.agent != "team" else ("analyst" if r.intent == "question" else "strategist")
        reply = dict(reply_to=m["id"], to="you", campaign=r.campaign, thread=thread)
        if not dm or dm == "nova":
            # The team channel: Nova, the chief of staff, answers what is for the whole team and hands the
            # rest to the agent whose job it is; that agent then replies in the channel.
            mentioned = bool(m.get("to")) and m.get("to") not in ("nova", "team")
            if r.intent == "question" and not mentioned:
                self.answer("nova", r, m, reply)
                return
            if r.intent == "chat":
                post(self.store, "nova", "Hi, I'm Nova, the team's chief of staff. Tell me what you need here and I'll "
                     "get the right agent on it, or message an agent directly. Everyone on the team reads this channel.",
                     **reply)
                return
            handoff = "the Operator" if r.action in ("pause", "resume") else f"@{NAMES.get(agent, agent)}"
            if r.intent == "action" and r.action == "go" and r.agent == "team":
                handoff = "the team"
            post(self.store, "nova", f"{handoff}, over to you: {r.summary.strip()[:300]}", **{**reply, "to": agent})
        if r.intent == "question":
            self.answer(agent, r, m, reply)
        elif r.intent == "action" and r.action in ("pause", "resume"):
            self.propose(r, m, reply)
        elif r.intent == "action" and r.action == "go":
            self.go(agent if r.agent != "team" else "team", r, reply)
        elif r.intent == "instruction":
            self.instruct(agent, r, m, reply)
        else:
            post(self.store, agent, "Hi! Tell me what you need, or ask me a question about my work.", **reply)

    # ------------------------------------------------------------------ notes for a document (profile, ICP)
    def doc_notes(self, agent: str, msgs: list[dict]) -> int:
        """Notes for the document an agent writes (DOC_AGENTS): each is added to inputs/chat-notes.md (once), then
        the agent writes one new version for all of them, left for a person to approve. When that cannot happen
        now (the document it builds on is not approved, no AI credit, a spending limit, an error), the messages
        stay for the next run."""
        from gtm.autopilot import AI_ONLY_STEPS, OutOfBudget
        from gtm.llm import is_out_of_credit
        spec, ap = DOC_AGENTS[agent], self.ap
        msgs = [m for m in msgs if m.get("id")]
        if not msgs:
            return 0
        ids = [m["id"] for m in msgs]
        if spec.needs and not self.store.is_approved(spec.needs[0]):
            self.keep.update(ids)
            self._doc_reply(agent, msgs, spec.needs[1])
            return 0
        noted = set(_handled(self.store))
        new = [m for m in msgs if f"{m['id']}:noted" not in noted]
        if new:
            add_chat_notes(self.store, new)
            _mark(self.store, [f"{m['id']}:noted" for m in new])
        if ap.no_ai:
            ap._ai_wait("", AI_ONLY_STEPS[spec.step])
            self.keep.update(ids)
            return 0
        try:
            ap._check_budget()
            version = getattr(ap.pipe, spec.method)()
        except OutOfBudget as exc:
            self.keep.update(ids)
            ap.report.waiting.append(f"the next run for {AI_ONLY_STEPS[spec.step]} ({exc})")
            self._doc_reply(agent, msgs, f"Your note is saved, but I can't write the {spec.label} right now: "
                            f"{exc}. I'll do it on a later run.")
            return 0
        except Exception as exc:  # noqa: BLE001 - the note is kept and tried again on the next run
            self.keep.update(ids)
            if is_out_of_credit(exc) or "credit balance is too low" in str(exc):
                raise                                  # the run's out-of-credit handling takes it from here
            log.exception("%s could not write the %s from the chat", NAMES[agent], spec.label)
            ap.report.errors.append(f"{spec.step}: {type(exc).__name__}: {exc}")
            self._doc_reply(agent, msgs, f"Sorry, I couldn't write the {spec.label} this time. Your note is "
                            "saved, and I'll try again on the next run.")
            return 0
        try:
            from gtm.jobs import write_review
            write_review(self.store, spec.doc)         # the readable vN.md beside vN.json, as the job does
        except Exception:  # noqa: BLE001 - the document itself is saved
            log.exception("Could not write the readable %s", spec.label)
        _mark(self.store, ids)
        self._doc_reply(agent, msgs, spec.done(version, len(msgs)), dedupe=False)
        ap.report.actions.append(f"wrote {spec.label} version {version} from {len(msgs)} chat note(s)")
        return len(msgs)

    def _doc_reply(self, agent: str, msgs: list[dict], text: str, dedupe: bool = True) -> None:
        """One reply from the agent per conversation, to its newest message."""
        last: dict[str, dict] = {}
        for m in msgs:
            last[str(m.get("thread") or "team")] = m
        recent = outbox(self.store)[-40:] if dedupe else []
        for thread, m in last.items():
            if any(o.get("from") == agent and o.get("text") == text and o.get("thread") == thread for o in recent):
                continue                               # said already: a retry each run must not repeat it
            post(self.store, agent, text, to="you", reply_to=m["id"], thread=thread)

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
        thread = str(target.get("thread") or "team")
        if sender is None or not rec.get("campaign_id"):
            post(self.store, "operator", f"I couldn't {act} {name}: Instantly isn't connected.", to="you",
                 campaign=camp, reply_to=m["id"], thread=thread)
            return
        (sender.pause if act == "pause" else sender.activate)(rec["campaign_id"])
        self.ap._emit("campaign.paused" if act == "pause" else "campaign.activated", camp, by=m.get("by", ""),
                      via="chat")
        _mark(self.store, [f"{target['id']}:done"])
        post(self.store, "operator", f"Done: {name} is {'paused' if act == 'pause' else 'sending again'} in "
             f"Instantly (confirmed by {m.get('by') or 'the team'}).", to="you", campaign=camp, reply_to=m["id"],
             thread=thread)
