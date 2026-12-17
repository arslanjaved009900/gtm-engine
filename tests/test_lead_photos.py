"""Profile photos and company logos on leads: every source that has them fills them, never with junk, and a
known picture is never replaced by nothing."""

import json
from datetime import timedelta

import httpx2 as httpx
import pytest
from test_linkedin import MON_10_NY, SLUG, fake_with_profiles, make_ap, setup_campaign
from test_providers import client as http_client, filters

from gtm import agentspec
from gtm.leads import IMAGE_URL_MAX, Lead, LeadStore, image_url, remember_images
from gtm.providers.apollo import Apollo, person_to_lead
from gtm.providers.unipile import Unipile, company_logo, profile_photo
from gtm.signals import lead_from, person_from, with_profile
from gtm.store import ClientStore

PHOTO = "https://media.licdn.com/dms/image/v2/abc/profile-displayphoto-shrink_100_100/0?e=1&t=x"
LOGO = "https://media.licdn.com/dms/image/v2/xyz/company-logo_100_100/0?e=1&t=y"


@pytest.fixture
def client(settings, brain, general_icp) -> ClientStore:
    s = ClientStore(settings.data_dir, "northwind")
    for doc, model in (("brain", brain), ("general_icp", general_icp)):
        s.save(doc, model)
        s.approve(doc, by="lead")
    return s


def lead(**kw) -> Lead:
    return Lead(**{"key": "apollo:a1", "source": "apollo", "source_id": "a1", "first_name": "Pat", **kw})


# --------------------------------------------------------------------------- the model and merge rules
def test_image_url_accepts_only_http_links_of_sane_length():
    assert image_url(PHOTO) == PHOTO
    assert image_url("  http://x.io/a.png ") == "http://x.io/a.png"
    for bad in ("", None, 3, "javascript:alert(1)", "data:image/png;base64,AAAA", "ftp://x.io/a.png", "/a.png",
                "https://", "https://x.io/a b.png", "https://x.io/" + "a" * IMAGE_URL_MAX):
        assert image_url(bad) == "", bad


def test_old_rows_load_and_new_rows_carry_the_fields(tmp_path):
    old = lead().model_dump()
    old.pop("photo_url"), old.pop("company_logo_url")
    (tmp_path / "leads.jsonl").write_text(json.dumps(old) + "\n")
    store = LeadStore(tmp_path)
    loaded = store.load()
    assert loaded[0].photo_url == "" and loaded[0].company_logo_url == ""
    loaded[0].fill_images(PHOTO, LOGO)
    store.save(loaded)
    row = json.loads((tmp_path / "leads.jsonl").read_text())
    assert row["photo_url"] == PHOTO and row["company_logo_url"] == LOGO


def test_a_bad_link_in_a_row_or_a_source_is_dropped():
    assert lead(photo_url="javascript:x", company_logo_url="nope").photo_url == ""
    assert Lead.model_validate_json(lead(photo_url=PHOTO).model_dump_json().replace("https", "file")).photo_url == ""


def test_fill_never_replaces_a_known_picture_and_never_with_nothing():
    x = lead(photo_url=PHOTO)
    assert x.fill_images("", LOGO) == ["company_logo_url"]
    assert x.fill_images("https://other/p.png", "https://other/l.png") == []
    assert (x.photo_url, x.company_logo_url) == (PHOTO, LOGO)
    y = lead()
    assert y.fill_images("not a url", "") == [] and y.photo_url == ""


def test_enrichment_answer_fills_the_pictures_with_the_identity():
    x = lead(last_name="L***")
    changed = x.fill_identity({"last_name": "Lee", "photo_url": PHOTO, "company_logo_url": LOGO})
    assert set(changed) == {"last_name", "photo_url", "company_logo_url"}
    assert x.fill_identity({"photo_url": "", "company_logo_url": ""}) == [] and x.photo_url == PHOTO


# --------------------------------------------------------------------------- Apollo
def test_apollo_search_and_bulk_match_give_photo_and_logo():
    def handler(req):
        if req.url.path.endswith("api_search"):
            return httpx.Response(200, json={"total_entries": 2, "people": [
                {"id": "a1", "first_name": "Pat", "photo_url": PHOTO,
                 "organization": {"name": "Acme", "primary_domain": "acme.com", "logo_url": LOGO}},
                {"id": "a2", "first_name": "Sam", "photo_url": None, "organization": {"name": "Hooli",
                                                                                     "primary_domain": "hooli.com"}}]})
        return httpx.Response(200, json={"matches": [
            {"id": "a1", "first_name": "Pat", "photo_url": "https://cdn.apollo.io/new.jpg",
             "organization": {"logo_url": "https://cdn.apollo.io/new-logo.png"}},
            {"id": "a2", "first_name": "Sam", "photo_url": "https://cdn.apollo.io/sam.jpg",
             "organization": {"logo_url": "https://cdn.apollo.io/hooli.png"}}]})

    a = Apollo("key", client=http_client("https://api.apollo.io", handler))
    page = a.search(filters(), 1)
    pat, sam = page.leads
    assert (pat.photo_url, pat.company_logo_url) == (PHOTO, LOGO)
    assert (sam.photo_url, sam.company_logo_url) == ("", "")
    r = a.enrich(page.leads, max_credits=10)
    for x in page.leads:
        x.fill_identity(r.people[x.key])
    assert (pat.photo_url, pat.company_logo_url) == (PHOTO, LOGO)                     # kept, not replaced
    assert (sam.photo_url, sam.company_logo_url) == ("https://cdn.apollo.io/sam.jpg", "https://cdn.apollo.io/hooli.png")


def test_person_to_lead_ignores_a_non_url_photo():
    x = person_to_lead({"id": "a9", "first_name": "Al", "photo_url": "static/avatar.png",
                        "organization": {"name": "X", "logo_url": "https://x.io/logo.png"}})
    assert x.photo_url == "" and x.company_logo_url == "https://x.io/logo.png"


# --------------------------------------------------------------------------- preview leads
def test_preview_lead_takes_photo_and_logo():
    x = agentspec._lead_from_preview({"name": "Ann Lee", "company": "Acme", "domain": "acme.com",
                                      "photo_url": PHOTO, "logo_url": LOGO})
    assert (x.photo_url, x.company_logo_url) == (PHOTO, LOGO)
    y = agentspec._lead_from_preview({"name": "Ann Lee", "domain": "acme.com", "photo_url": "x", "logo_url": None})
    assert (y.photo_url, y.company_logo_url) == ("", "")


# --------------------------------------------------------------------------- Unipile / Signal Scout
def test_unipile_profile_photo_and_company_logo_are_read_defensively():
    prof = {"id": "P1", "profile_picture_url": PHOTO, "profile_picture_url_large": PHOTO + "large",
            "specifics": {"experience": [
                {"job_title": "VP", "ended_on": "2020", "company": {"name": "Old", "logo": "https://old/l.png"}},
                {"job_title": "CFO", "company": {"name": "Acme", "logo": LOGO}}]}}
    assert Unipile.photo(prof) == PHOTO and Unipile.company_logo(prof) == LOGO
    assert profile_photo({"profile_picture_url_large": PHOTO}) == PHOTO
    assert profile_photo({"profile_picture_url": "", "specifics": {"profile_picture_url": PHOTO}}) == PHOTO
    assert profile_photo(None) == "" and profile_photo({"profile_picture_url": "data:x"}) == ""
    assert company_logo({"work_experience": [{"company": "Acme", "company_picture_url": LOGO}]}) == LOGO
    assert company_logo({"specifics": {"experience": "nope"}}) == "" and company_logo([]) == ""


def test_signal_lead_carries_the_photo_from_the_row_and_the_logo_from_the_profile():
    person = person_from({"id": "P1", "public_identifier": "pat-lee", "first_name": "Pat", "last_name": "Lee",
                          "headline": "CFO at Acme", "profile_picture_url": PHOTO})
    assert person["photo_url"] == PHOTO
    person = with_profile(person, {"id": "P1", "specifics": {"experience": [
        {"job_title": "CFO", "company": {"name": "Acme", "logo": LOGO}}]}})
    x = lead_from(person, {"group": "post", "text": "t", "url": "https://linkedin.com/p/1"})
    assert (x.photo_url, x.company_logo_url) == (PHOTO, LOGO)


# --------------------------------------------------------------------------- a profile visit stores the photo
def test_remember_images_updates_the_lead_and_the_file_only_when_empty(tmp_path):
    a, b = lead(), lead(key="apollo:a2", source_id="a2", photo_url=PHOTO)
    LeadStore(tmp_path).save([a, b])
    mem_a = LeadStore(tmp_path).load()[0]
    assert remember_images(tmp_path, mem_a, PHOTO, LOGO)
    assert (mem_a.photo_url, mem_a.company_logo_url) == (PHOTO, LOGO)
    saved = {x.key: x for x in LeadStore(tmp_path).load()}
    assert saved["apollo:a1"].photo_url == PHOTO and saved["apollo:a1"].company_logo_url == LOGO
    mem_b = saved["apollo:a2"]
    assert not remember_images(tmp_path, mem_b, "https://new/p.png") and mem_b.photo_url == PHOTO
    assert not remember_images(tmp_path / "missing", lead(key="apollo:zz"), "")


def test_inviting_on_linkedin_stores_the_profile_photo_once(client, settings):
    setup_campaign(client, n=2)
    folder = client.dir / "campaigns" / SLUG
    leads = LeadStore(folder).load()
    leads[1].photo_url = "https://apollo/pat2.jpg"                  # already known: kept
    LeadStore(folder).save(leads)
    fake, clock = fake_with_profiles(2), [MON_10_NY]
    for i in (1, 2):
        fake.profiles[f"pat-{i}"]["profile_picture_url"] = f"https://media.licdn.com/pat-{i}.jpg"
    make_ap(client, settings, fake, clock).linkedin()
    clock[0] += timedelta(hours=3)
    make_ap(client, settings, fake, clock).linkedin()
    assert len(fake.invites) == 2
    by = {x.linkedin_url: x for x in LeadStore(folder).load()}
    assert by["https://www.linkedin.com/in/pat-1/"].photo_url == "https://media.licdn.com/pat-1.jpg"
    assert by["https://www.linkedin.com/in/pat-2/"].photo_url == "https://apollo/pat2.jpg"


def test_a_profile_visit_step_stores_the_photo(client, settings):
    from test_sequence import TreeUnipile, tree_campaign
    from test_sequence import make_ap as seq_ap
    folder = tree_campaign(client, {"version": 1, "start": "a", "nodes": {"a": {"type": "linkedin_visit",
                                                                                   "next": None}}},
                           n=1, emails=False)
    fake = TreeUnipile(1)
    fake.profiles["pat-1"]["profile_picture_url"] = PHOTO
    seq_ap(client, settings, fake, [MON_10_NY]).sequences()
    assert LeadStore(folder).load()[0].photo_url == PHOTO


def test_a_fresh_linkedin_photo_replaces_an_expired_one():
    from gtm.leads import Lead
    lead = Lead(key="k", source="apollo", source_id="1", photo_url="https://media.licdn.com/a.jpg?e=1")
    assert lead.fill_images("https://media.licdn.com/a.jpg?e=2") == ["photo_url"]
    assert lead.fill_images("https://other.example/b.jpg") == []
