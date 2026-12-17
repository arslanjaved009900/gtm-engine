"""The email and LinkedIn writers carry the one-person craft, not only the shared sequence."""

from conftest import FakeLLM

from gtm.agents.base import skill
from gtm.agents.copywriter import PersonalEmail, PersonalMessage, write_personal_email, write_personal_linkedin


def test_skills_tell_the_writer_how_one_person_should_sound():
    email, linkedin = skill("copywriter"), skill("linkedin_copywriter")
    for text in (email, linkedin):
        assert "One message for one person" in text
        assert 'Do not write "I saw"' in text
        assert "Do not invent a number" in text
    assert "Never over 100" in email
    assert "leaves the subject empty" in email
    assert "never describes the product" in linkedin
    assert "Under 200 characters" in linkedin
    # Shared sequences still have their shape. The one-person section does not replace it.
    assert "Writing a challenger" in email
    assert "invite_note" in linkedin


def test_personal_writers_ask_for_one_person(settings, brain):
    llm = FakeLLM({
        "PersonalEmail": [PersonalEmail(subject="close this month", body="Hi Sam.\n\nWorth a look?")],
        "PersonalMessage": [PersonalMessage(text="Hi Sam. Worth a look?")],
    })
    lead = {"first_name": "Sam", "title": "CFO", "company": "Acme"}
    write_personal_email(llm, settings, brain=brain, icp={}, brief={}, lead=lead,
                         step_brief="A first note on the close.", follow_up=False, earlier="")
    write_personal_linkedin(llm, settings, brain=brain, icp={}, brief={}, lead=lead,
                            step_brief="After they accept.", follow_up=True, earlier="Hi Sam")
    assert llm.calls[0][0] == "PersonalEmail"
    assert "one email for one person" in llm.calls[0][1]
    assert "Acme" in llm.calls[0][1]
    assert llm.calls[1][0] == "PersonalMessage"
    assert "one message for one person" in llm.calls[1][1]
    assert "a new point" in llm.calls[1][1]
