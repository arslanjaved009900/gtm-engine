import json

from gtm import activity


def test_nothing_is_written_until_bound(tmp_path):
    activity.step("qualifier", "x")
    with activity.waiting("Treg", "find"):
        pass
    assert not any(tmp_path.iterdir())


def test_reports_step_progress_waiting_and_finish(tmp_path):
    path = tmp_path / "autopilot" / "activity.json"
    activity.bind(path, 7, "autopilot")
    activity.step("list_builder", "Looking up work emails", "camp", total=40, unit="leads")
    activity.progress(12)
    with activity.waiting("Treg", "treg.people.email.find"):
        live = json.loads(path.read_text())
        assert live["waiting"]["vendor"] == "Treg" and live["agent"] == "list_builder"
    activity.note("camp: list +12 found")
    activity.finish(True, "done")
    s = json.loads(path.read_text())
    assert s["state"] == "done" and s["waiting"] is None and s["done"] == 12 and s["total"] == 40
    assert s["calls"]["Treg"]["n"] == 1 and s["slowest"]["vendor"] == "Treg"
    assert s["recent"][0]["text"] == "camp: list +12 found"
    activity.step("x", "after finish")                     # unbound again: no writes
    assert json.loads(path.read_text())["agent"] == "list_builder"
