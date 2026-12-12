from conftest import make_sequence

from gtm.checks import check_sequence


def rules(seq, brain, brief, severity=None):
    out = []
    for issues in check_sequence(seq, brain=brain, brief=brief).values():
        out += [i.rule for i in issues if severity is None or i.severity == severity]
    return out


def test_clean_sequence_has_no_blocks(brain, brief):
    assert rules(make_sequence(), brain, brief, "block") == []


def test_unknown_proof_id_blocks(brain, brief):
    assert "unsupported-claim" in rules(make_sequence(proof_id="P9"), brain, brief, "block")


def test_link_in_step_one_blocks(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[0].body += "\nSee https://northwind.example/case"
    assert "links" in rules(seq, brain, brief, "block")


def test_fake_reply_subject_blocks(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[0].subject = "Re: our call"
    assert "deceptive-subject" in rules(seq, brain, brief, "block")


def test_undefined_variable_blocks(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[1].body += " {{recent_funding}}"
    assert "unknown-variable" in rules(seq, brain, brief, "block")


def test_unnameable_customer_blocks(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[1].body = "Globex saved 60 hours a month. Worth a look?\n\nDana"
    assert "unnamed-customer" in rules(seq, brain, brief, "block")


def test_forbidden_claim_blocks(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[1].body = "We offer guaranteed ROI. Interested?\n\nDana"
    assert "forbidden-claim" in rules(seq, brain, brief, "block")


def test_banned_phrase_and_meeting_ask_warn(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[0].body = "I hope this email finds you well. Can we book a call this week?\n\nDana"
    warns = rules(seq, brain, brief, "warn")
    assert "banned-phrase" in warns and "cta-type" in warns


def test_long_step_one_warns(brain, brief):
    seq = make_sequence()
    seq.variants[0].steps[0].body = "word " * 120
    assert "length" in rules(seq, brain, brief, "warn")
