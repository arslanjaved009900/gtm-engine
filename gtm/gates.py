"""Cheap checks in code, run before any paid step (scoring, email lookup, web research).

Research used to be the filter: it ruled out most companies for facts the company data already
held (no open job for a hiring trigger, a company outside the size range), after paying for the
research. Each check here acts only on data we have; when the data is missing, the lead passes
and the later steps decide. A failed check reads "disqualified: ..." so the lead can go into a
lead pool for another campaign.
"""

from __future__ import annotations

import re

from gtm.leads import Lead
from gtm.schemas import CampaignICP

LISTED_TITLES = 12          # treg_company keeps 6 sales and 6 other job titles per company


def _range(text: str) -> tuple[int, int] | None:
    """'11-50', '11 to 50', '8', '10,001+' -> (low, high)."""
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", text or "")]
    if not nums:
        return None
    if "+" in text:
        return nums[0], 10**9
    return (nums[0], nums[-1]) if len(nums) > 1 else (nums[0], nums[0])


def size_check(lead: Lead, icp: CampaignICP) -> str:
    wanted = [r for r in (_range(x) for x in icp.search_filters.employee_ranges) if r]
    have = _range(lead.company_info.get("employees", ""))
    if not wanted or not have or any(have[0] <= hi and have[1] >= lo for lo, hi in wanted):
        return ""
    return (f"disqualified: company size outside the {', '.join(icp.search_filters.employee_ranges)} "
            f"employee range ({lead.company_info['employees']})")


def trigger_check(lead: Lead, icp: CampaignICP) -> str:
    """A hiring trigger needs a matching open job. Only judged when the company's jobs were looked up
    and every one of them is listed."""
    keywords = [k.strip().lower() for k in icp.search_filters.job_posting_keywords if k.strip()]
    info = lead.company_info
    if not keywords or "open_jobs" not in info:
        return ""
    try:
        if int(info["open_jobs"]) > LISTED_TITLES:        # not every title is listed: cannot rule out
            return ""
    except ValueError:
        return ""
    titles = f"{info.get('sales_job_titles', '')}; {info.get('other_job_titles', '')}".lower()
    if any(re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", titles) for k in keywords):
        return ""
    return "disqualified: no open job posting matches the campaign trigger"


def gate(lead: Lead, icp: CampaignICP) -> str:
    """The first reason this lead cannot fit the campaign, or ''."""
    return size_check(lead, icp) or trigger_check(lead, icp)
