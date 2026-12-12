"""`gtm` command line: runs the Phase 1 agents and the approval gates."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from pathlib import Path

from gtm.config import Settings
from gtm.store import ClientStore, GateError, slugify

TEMPLATES = Path(__file__).resolve().parent / "templates"
DOCS = ("brain", "general_icp", "campaign_icp", "sequence")


def _store(settings: Settings, client: str) -> ClientStore:
    return ClientStore(settings.data_dir, client)


def _pipeline(store: ClientStore, settings: Settings):
    from gtm.llm import ClaudeLLM  # imported lazily so offline commands need no credentials
    from gtm.pipeline import Pipeline
    return Pipeline(store, ClaudeLLM(settings), settings)


def cmd_init(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    if store.exists():
        sys.exit(f"{store.dir} already exists.")
    (store.dir / "inputs").mkdir(parents=True)
    text = (TEMPLATES / "intake.yaml").read_text()
    if args.name:
        text = text.replace('  name: ""                      # 1.', f'  name: {json.dumps(args.name)}  # 1.', 1)
    if args.website:
        text = text.replace('  website: ""', f'  website: {json.dumps(args.website)}', 1)
    (store.dir / "intake.yaml").write_text(text)
    print(f"Created {store.dir}/intake.yaml. Fill it in, drop transcripts or case studies "
          f"(.md/.txt) into {store.dir}/inputs/, then run: gtm intake {args.client}")


def cmd_new_campaign(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    campaign = slugify(args.name)
    folder = store.dir / "campaigns" / campaign
    if (folder / "brief.yaml").exists():
        sys.exit(f"{folder}/brief.yaml already exists.")
    folder.mkdir(parents=True)
    text = (TEMPLATES / "brief.yaml").read_text().replace('name: ""', f"name: {json.dumps(args.name)}", 1)
    (folder / "brief.yaml").write_text(text)
    print(f"Created {folder}/brief.yaml. Fill it in, then run: gtm campaign-icp {args.client} {campaign}")


def cmd_intake(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).intake(research=not args.no_research)
    print(f"Saved business brain v{v}. Review: gtm show {args.client} brain\n"
          f"Then approve (gate G1): gtm approve {args.client} brain --by <name>")


def cmd_general_icp(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).general_icp()
    print(f"Saved general ICP v{v}. Review: gtm show {args.client} general_icp\n"
          f"Then approve (gate G1): gtm approve {args.client} general_icp --by <name>")


def cmd_campaign_icp(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = _pipeline(store, settings).campaign_icp(args.campaign)
    print(f"Saved campaign ICP v{v}. Review: gtm show {args.client} campaign_icp --campaign {args.campaign}\n"
          f"Then approve (gate G1): gtm approve {args.client} campaign_icp --campaign {args.campaign} --by <name>")


def cmd_write(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    result = _pipeline(store, settings).write_copy(args.campaign)
    state = "passed the critic" if result.verdict.passed else "did NOT pass the critic"
    print(f"Saved sequence v{result.sequence_version} after {result.rounds} round(s); it {state}.")
    for reason in result.verdict.reasons:
        print(f"  - {reason}")
    print(f"Review: gtm show {args.client} sequence --campaign {args.campaign}\n"
          f"Then approve (gate G2): gtm approve {args.client} sequence --campaign {args.campaign} --by <name>")


def cmd_approve(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    v = store.approve(args.doc, by=args.by, campaign=args.campaign)
    print(f"Approved {store.key(args.doc, args.campaign)} v{v} for {args.client} (by {args.by}).")


def cmd_show(args, settings: Settings) -> None:
    from gtm import render
    from gtm.schemas import BusinessBrain, CampaignICP, Critique, GeneralICP, Sequence

    store = _store(settings, args.client)
    if args.doc == "brain":
        md = render.brain_md(store.load("brain", BusinessBrain, version=args.version))
    elif args.doc == "general_icp":
        md = render.general_icp_md(store.load("general_icp", GeneralICP, version=args.version))
    elif args.doc == "campaign_icp":
        md = render.campaign_icp_md(store.load("campaign_icp", CampaignICP, args.campaign, args.version))
    else:
        seq = store.load("sequence", Sequence, args.campaign, args.version)
        try:
            crit = store.load("critique", Critique, args.campaign, args.version)
        except FileNotFoundError:
            crit = None
        md = render.sequence_md(seq, crit)
    if args.out:
        Path(args.out).write_text(md)
        print(f"Wrote {args.out}")
    else:
        print(md)


def cmd_status(args, settings: Settings) -> None:
    store = _store(settings, args.client)
    status = store.status()
    if not status:
        print(f"No documents yet for {args.client}.")
    for key, s in sorted(status.items()):
        mark = f"approved by {s['approved_by']}" if s["approved"] else "draft, needs review"
        print(f"{key:40} v{s['version']:<3} {mark}  ({s['updated_at']})")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gtm", description="Outbound GTM agents, Phase 1.")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="Create a client folder with the intake form.")
    s.add_argument("client"); s.add_argument("--name"); s.add_argument("--website")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("intake", help="Intake Analyst: build the business brain.")
    s.add_argument("client"); s.add_argument("--no-research", action="store_true",
                                             help="Skip website research (no web tools).")
    s.set_defaults(func=cmd_intake)

    s = sub.add_parser("general-icp", help="ICP Strategist: client-wide ICP.")
    s.add_argument("client"); s.set_defaults(func=cmd_general_icp)

    s = sub.add_parser("new-campaign", help="Create a campaign brief to fill in.")
    s.add_argument("client"); s.add_argument("name"); s.set_defaults(func=cmd_new_campaign)

    s = sub.add_parser("campaign-icp", help="ICP Strategist: narrow ICP for one campaign.")
    s.add_argument("client"); s.add_argument("campaign"); s.set_defaults(func=cmd_campaign_icp)

    s = sub.add_parser("write", help="Copywriter + Copy Critic loop for one campaign.")
    s.add_argument("client"); s.add_argument("campaign"); s.set_defaults(func=cmd_write)

    s = sub.add_parser("approve", help="Approve the latest version of a document (gates G1/G2).")
    s.add_argument("client"); s.add_argument("doc", choices=DOCS)
    s.add_argument("--campaign"); s.add_argument("--by", required=True)
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("show", help="Render a document as markdown for review.")
    s.add_argument("client"); s.add_argument("doc", choices=DOCS)
    s.add_argument("--campaign"); s.add_argument("--version", type=int); s.add_argument("--out")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("status", help="List documents and their approval state.")
    s.add_argument("client"); s.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    if getattr(args, "doc", None) in {"campaign_icp", "sequence"} and not args.campaign:
        sys.exit(f"--campaign is required for {args.doc}.")
    settings = Settings()
    try:
        args.func(args, settings)
    except (GateError, FileNotFoundError, ValueError) as e:
        sys.exit(str(e))
    except Exception as e:  # surface model/API failures cleanly
        from gtm.llm import LLMError
        import anthropic
        if isinstance(e, (LLMError, anthropic.APIError)):
            sys.exit(f"Model call failed: {e}")
        raise


if __name__ == "__main__":
    main()
