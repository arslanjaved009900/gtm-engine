from test_phase2 import person

from gtm.gates import gate, size_check, trigger_check


def lead(**info):
    x = person(1, "acme.com")
    x.company_info = info
    return x


def test_size_outside_the_range_is_left_out(campaign_icp):
    campaign_icp.search_filters.employee_ranges = ["11-50", "51-200"]
    assert size_check(lead(employees="1 to 10"), campaign_icp) == \
        "disqualified: company size outside the 11-50, 51-200 employee range (1 to 10)"
    assert size_check(lead(employees="8"), campaign_icp)
    assert size_check(lead(employees="11 to 50"), campaign_icp) == ""
    assert size_check(lead(employees="201 to 500"), campaign_icp)
    assert size_check(lead(), campaign_icp) == ""                        # unknown size: let it through


def test_hiring_trigger_needs_a_matching_open_job(campaign_icp):
    campaign_icp.search_filters.job_posting_keywords = ["SDR", "Business Development Representative"]
    assert trigger_check(lead(open_jobs="2", sales_job_titles="Account Executive", other_job_titles="Engineer"),
                         campaign_icp) == "disqualified: no open job posting matches the campaign trigger"
    assert trigger_check(lead(open_jobs="1", sales_job_titles="Senior SDR (US)"), campaign_icp) == ""
    assert trigger_check(lead(open_jobs="0"), campaign_icp)
    assert trigger_check(lead(), campaign_icp) == ""                     # jobs never looked up
    assert trigger_check(lead(open_jobs="40", sales_job_titles="AE"), campaign_icp) == ""   # list cut short
    campaign_icp.search_filters.job_posting_keywords = []
    assert trigger_check(lead(open_jobs="0"), campaign_icp) == ""        # no hiring trigger: no check


def test_gate_reads_as_a_reusable_disqualifier(campaign_icp):
    campaign_icp.search_filters.employee_ranges = ["11-50"]
    from gtm.leadpool import reason_group
    reason = gate(lead(employees="2 to 10"), campaign_icp)
    assert reason.startswith("disqualified:") and reason_group(reason) == "company size outside the 11-50 employee range"
