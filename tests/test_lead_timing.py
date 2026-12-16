from datetime import date

import pytest

from gtm.providers.base import SenderAccount
from gtm.sending import plan_capacity, plan_schedule, zone_for

WINTER, SUMMER = date(2026, 12, 17), date(2026, 7, 15)


@pytest.mark.parametrize("location,zone", [
    ("London, England, United Kingdom", "Europe/London"), ("United Kingdom", "Europe/London"),
    ("Leeds, England, United Kingdom", "Europe/London"), ("London Area, United Kingdom", "Europe/London"),
    ("San Francisco Bay Area", "America/Los_Angeles"), ("Greater Boston", "America/New_York"),
    ("New York City Metropolitan Area", "America/New_York"), ("Austin, Texas Metropolitan Area", "America/Chicago"),
    ("Dallas-Fort Worth Metroplex", "America/Chicago"), ("Denver, Colorado, United States", "America/Denver"),
    ("Greater Phoenix Area", "America/Phoenix"), ("Seattle, Washington, United States", "America/Los_Angeles"),
    ("Washington, District of Columbia, United States", "America/New_York"),
    ("Washington DC-Baltimore Area", "America/New_York"), ("Toronto, Ontario, Canada", "America/Toronto"),
    ("Berlin, Germany", "Europe/Berlin"), ("Sydney, New South Wales, Australia", "Australia/Sydney"),
    ("Bengaluru, Karnataka, India", "Asia/Kolkata"), ("United States", None), ("", None), ("Remote", None),
])
def test_lead_locations_give_their_time_zone(location, zone):
    assert zone_for(location) == zone


@pytest.mark.parametrize("day", [WINTER, SUMMER])
def test_one_region_gets_its_own_full_working_day(day):
    s = plan_schedule(["Leeds, England, United Kingdom"] * 5, today=day)
    assert (s.timezone, s.start, s.end, s.outside) == ("Europe/Isle_of_Man", "09:00", "17:00", {})
    s = plan_schedule(["San Francisco Bay Area"] * 5, today=day)          # Pacific, written in Eastern time
    assert (s.timezone, s.start, s.end) == ("America/Detroit", "12:00", "20:00")


@pytest.mark.parametrize("day", [WINTER, SUMMER])
def test_uk_and_us_east_share_the_overlap_and_pacific_is_reported(day):
    s = plan_schedule(["London, United Kingdom"] * 6 + ["Greater Boston"] * 3 + ["San Francisco Bay Area"] * 2,
                      min_minutes=180, today=day)
    assert (s.timezone, s.start, s.end) == ("Europe/Isle_of_Man", "14:00", "17:00")   # 9-12 in Boston
    assert (s.covered, s.total, s.outside) == (9, 11, {"US Pacific": 2})
    assert "2 in US Pacific get emails outside their working hours" in s.summary()


def test_a_window_too_short_for_the_inboxes_goes_to_the_largest_group():
    # 15 emails at 9-15 minutes apart need about 3 hours; UK and US Central overlap only 2.
    s = plan_schedule(["London, United Kingdom"] * 6 + ["Greater Chicago Area"] * 4, min_minutes=180, today=WINTER)
    assert (s.timezone, s.start, s.end, s.outside) == ("Europe/Isle_of_Man", "09:00", "17:00", {"US Central": 4})


def test_no_known_locations_leave_the_regional_default():
    assert plan_schedule(["United States", "Remote", ""]) is None


def test_capacity_uses_each_inbox_real_limit_and_shares_it():
    accounts = [SenderAccount("a@x.com", True, 99, 15), SenderAccount("b@x.com", True, 99, 40),
                SenderAccount("c@x.com", True, 99, None)]
    cap = plan_capacity(["a@x.com", "b@x.com", "c@x.com"], accounts, 25, {"a@x.com": 3})
    assert cap.per_inbox == {"a@x.com": 5, "b@x.com": 25, "c@x.com": 25}  # 15 split 3 ways; Guardian caps 40
    assert cap.total == 55 and cap.window_minutes == (40 * 12)
    cap.cap_total(20)
    assert cap.total == 20
