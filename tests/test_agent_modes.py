from gtm.autopilot import AGENT_MODES, AutopilotSettings, CampaignState, agent_mode, apply_agent_modes
from gtm.leads import jsonl_lines


def test_modes_follow_the_older_switches_until_chosen():
    cfg = AutopilotSettings(auto_approve=False, auto_activate=False, reply_mode="send")
    assert agent_mode(cfg, "reviewer") == "ask"
    assert agent_mode(cfg, "operator") == "ask"
    assert agent_mode(cfg, "reply_handler") == "auto"
    assert agent_mode(cfg, "strategist") == "auto"
    assert agent_mode(AutopilotSettings(auto_launch=False), "operator") == "manual"


def test_chosen_modes_drive_the_switches():
    cfg = apply_agent_modes(AutopilotSettings(agents={"reviewer": "ask", "operator": "manual",
                                                       "reply_handler": "off", "copywriter": "bogus"}))
    assert (cfg.auto_approve, cfg.auto_launch, cfg.auto_activate, cfg.reply_mode) == (False, False, False, "off")
    assert agent_mode(cfg, "copywriter") == "auto"            # an unknown mode falls back to the default
    cfg = apply_agent_modes(AutopilotSettings(agents={"operator": "ask", "reply_handler": "auto"}))
    assert (cfg.auto_launch, cfg.auto_activate, cfg.reply_mode) == (True, False, "send")


def test_every_agent_has_a_default_mode():
    assert all(modes and len(set(modes)) == len(modes) for modes in AGENT_MODES.values())
    assert AGENT_MODES["reply_handler"][0] == "ask"           # replies are drafted for a person by default


def test_off_makes_campaign_work_manual_but_not_replies(tmp_path):
    from gtm.autopilot import Autopilot

    class Store:
        dir = tmp_path

    class Pipe:
        store = Store()
    ap = Autopilot(Pipe(), AutopilotSettings(enabled=False, agents={"reply_handler": "auto"}))
    cs = CampaignState()
    assert ap.mode("list_builder") == "manual" and not ap._may("list_builder", cs)
    assert ap.mode("reply_handler") == "auto"
    cs.go = ["list_builder"]
    assert ap._may("list_builder", cs)
    ap._hold("copywriter", cs)
    assert cs.waiting_for.startswith("a person to tell @Copywriter to go ahead")
    on = Autopilot(Pipe(), AutopilotSettings(enabled=True))
    assert on._may("list_builder", CampaignState())


def test_jsonl_keeps_a_record_that_quotes_a_line_separator():
    text = '{"a": "one two"}\n{"b": 2}\n\n'
    assert jsonl_lines(text) == ['{"a": "one two"}', '{"b": 2}']
