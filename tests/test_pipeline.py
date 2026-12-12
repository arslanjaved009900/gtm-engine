import pytest
import yaml
from conftest import FakeLLM, make_critique, make_sequence

from gtm.cli import main
from gtm.pipeline import Pipeline
from gtm.schemas import Sequence
from gtm.store import ClientStore, GateError


@pytest.fixture
def client_dir(settings, monkeypatch):
    monkeypatch.setenv("GTM_DATA_DIR", str(settings.data_dir))
    main(["init", "northwind", "--name", "Northwind Ledger", "--website", "https://northwind.example"])
    main(["new-campaign", "northwind", "CFOs hiring controllers"])
    brief_path = settings.data_dir / "northwind/campaigns/cfos-hiring-controllers/brief.yaml"
    brief = yaml.safe_load(brief_path.read_text())
    brief.update(goal="15 meetings", offer_or_lead_magnet="Close benchmark")
    brief_path.write_text(yaml.safe_dump(brief))
    return ClientStore(settings.data_dir, "northwind")


def test_init_fills_intake(client_dir):
    intake = client_dir.read_intake()
    assert intake["company"]["name"] == "Northwind Ledger"
    assert intake["company"]["website"] == "https://northwind.example"
    assert len([k for k in intake]) == 7  # sections of the 25-question form


def test_full_phase1_flow_with_gates(client_dir, settings, brain, general_icp, campaign_icp):
    bad = make_sequence(proof_id="P9")          # round 1 cites a proof id that does not exist
    good = make_sequence()
    llm = FakeLLM({
        "BusinessBrain": [brain], "GeneralICP": [general_icp], "CampaignICP": [campaign_icp],
        "Sequence": [bad, good], "Critique": [make_critique(bad), make_critique(good)],
    })
    p = Pipeline(client_dir, llm, settings)

    assert p.intake(research=True) == 1
    assert (client_dir.dir / "inputs/_website_research.md").exists()
    with pytest.raises(GateError):
        p.general_icp()                          # brain not approved yet
    client_dir.approve("brain", by="lead")
    p.general_icp()
    with pytest.raises(GateError):
        p.campaign_icp("cfos-hiring-controllers")
    client_dir.approve("general_icp", by="lead")
    p.campaign_icp("cfos-hiring-controllers")
    with pytest.raises(GateError):
        p.write_copy("cfos-hiring-controllers")
    client_dir.approve("campaign_icp", by="lead", campaign="cfos-hiring-controllers")

    result = p.write_copy("cfos-hiring-controllers")
    assert result.rounds == 2 and result.verdict.passed
    revision_prompt = [c for c in llm.calls if c[0] == "Sequence"][1][1]
    assert "<critique>" in revision_prompt and "unsupported-claim" in revision_prompt
    saved = client_dir.load("sequence", Sequence, campaign="cfos-hiring-controllers")
    assert saved.variants[0].steps[0].claims[0].proof_id == "P1"
    assert not client_dir.is_approved("sequence", "cfos-hiring-controllers")   # G2 is a human step


def test_new_version_needs_fresh_approval(client_dir, brain):
    client_dir.save("brain", brain)
    client_dir.approve("brain", by="lead")
    assert client_dir.is_approved("brain")
    client_dir.save("brain", brain)
    assert not client_dir.is_approved("brain")


def test_copy_stops_after_max_rounds(client_dir, settings, brain, campaign_icp):
    client_dir.save("brain", brain); client_dir.approve("brain", by="lead")
    client_dir.save("campaign_icp", campaign_icp, campaign="cfos-hiring-controllers")
    client_dir.approve("campaign_icp", by="lead", campaign="cfos-hiring-controllers")
    seqs = [make_sequence() for _ in range(3)]
    llm = FakeLLM({"Sequence": seqs, "Critique": [make_critique(s, score=3) for s in seqs]})
    result = Pipeline(client_dir, llm, settings).write_copy("cfos-hiring-controllers")
    assert result.rounds == settings.max_revision_rounds + 1
    assert not result.verdict.passed and "average score" in result.verdict.reasons[0]


def test_show_renders_markdown(client_dir, brain, capsys, settings):
    client_dir.save("brain", brain)
    main(["show", "northwind", "brain"])
    out = capsys.readouterr().out
    assert "| P2 | metric |" in out and "(do not name)" in out
