import json

import pytest

from gtm import jobs
from gtm.store import ClientStore


class FakeGateway:
    def __init__(self, files):
        self.files = {f["path"]: f["content"] for f in files}
        self.pushed, self.finished = [], []

    def __call__(self, action, **body):
        if action == "pull":
            return {"files": [{"path": p, "content": c} for p, c in self.files.items()]}
        if action == "push":
            self.pushed.extend(body["files"])
            for f in body["files"]:
                self.files[f["path"]] = f["content"]
            return {"ok": True}
        if action == "spend":
            self.spend = body["rows"]
            return {"ok": True}
        if action == "finish":
            self.finished.append(body)
            return {"ok": True}
        raise AssertionError(action)


class FakeLLM:
    cost_usd = 0.42


class FakePipeline:
    def __init__(self, store, brain):
        self.store, self.brain = store, brain
        self.llm = FakeLLM()

    def intake(self):
        return self.store.save("brain", self.brain)

    def general_icp(self):
        self.store.require_approved("brain", gate="G1")
        raise AssertionError("not reached in tests")


@pytest.fixture(autouse=True)
def claude_key(monkeypatch):
    monkeypatch.setattr(jobs, "_SHARED_CLAUDE_KEY", "sk-test-shared")


def test_intake_job_pushes_brain_review_and_status(brain):
    gw = FakeGateway([{"path": "intake.yaml", "content": json.dumps({"company": {"name": "Acme"}})}])
    ok = jobs.process({"id": 1, "client": "acme", "command": "intake"}, gw,
                      make_pipeline=lambda store, settings: FakePipeline(store, brain))
    assert ok
    paths = {f["path"] for f in gw.pushed}
    assert {"brain/v1.json", "brain/v1.md", "status.json"} <= paths
    assert "intake.yaml" not in paths                      # unchanged files are not re-sent
    assert "Business brain" in gw.files["brain/v1.md"]
    assert gw.finished == [{"job": 1, "ok": True,
                            "log": "Business profile version 1 is ready to review. Claude cost about $0.42."}]
    assert gw.spend == [{"client": "acme", "campaign": "", "job_id": 1, "source": "claude",
                         "usd": 0.42, "detail": "intake"}]


def test_gate_failure_is_reported_in_plain_words(brain):
    gw = FakeGateway([{"path": "intake.yaml", "content": "{}"}])
    ok = jobs.process({"id": 2, "client": "acme", "command": "general_icp"}, gw,
                      make_pipeline=lambda store, settings: FakePipeline(store, brain))
    assert not ok
    assert gw.finished[0]["ok"] is False
    assert gw.finished[0]["log"].startswith("Waiting for an approval first.")


def test_campaign_step_needs_campaign(brain):
    gw = FakeGateway([])
    assert not jobs.process({"id": 3, "client": "acme", "command": "write"}, gw,
                            make_pipeline=lambda s, st: FakePipeline(s, brain))
    assert "needs a campaign" in gw.finished[0]["log"]


def test_unsafe_paths_are_not_written(tmp_path):
    written = jobs.write_files(tmp_path, "acme", [
        {"path": "../evil.txt", "content": "x"}, {"path": "/abs", "content": "x"},
        {"path": "a/./b", "content": "x"}, {"path": "ok/file.md", "content": "fine"}])
    assert written == {"ok/file.md": "fine"}
    assert not (tmp_path / "evil.txt").exists()


def test_page_approval_format_is_understood(tmp_path, brain):
    store = ClientStore(tmp_path, "acme")
    store.save("brain", brain)
    status = json.loads((tmp_path / "acme" / "status.json").read_text())
    status["brain"].update(approved=True, approved_by="me@example.com")   # what the page writes
    (tmp_path / "acme" / "status.json").write_text(json.dumps(status))
    assert store.is_approved("brain")


def test_usage_cost_counts_tokens_cache_and_searches():
    from types import SimpleNamespace as NS
    from gtm.llm import usage_cost
    u = NS(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=1_000_000,
           cache_creation_input_tokens=0, server_tool_use=NS(web_search_requests=3))
    assert round(usage_cost(u), 4) == round(4 + 2 + 0.2 + 0.03, 4)
    assert usage_cost(None) == 0.0


def test_list_step_without_apollo_key_explains_what_to_add(brain):
    pipe = FakePipeline(None, brain)
    pipe.missing_keys = ["APOLLO_API_KEY"]
    with pytest.raises(ValueError, match="Add APOLLO_API_KEY"):
        jobs.run_step({"command": "build_list", "campaign": "c1"}, None, pipe)
    with pytest.raises(ValueError, match="needs a campaign"):
        jobs.run_step({"command": "qualify"}, None, pipe)


def test_autopilot_job_reports_when_it_is_off(brain):
    gw = FakeGateway([{"path": "autopilot.json", "content": json.dumps({"enabled": False})}])
    ok = jobs.process({"id": 3, "client": "acme", "command": "autopilot"}, gw,
                      make_pipeline=lambda store, settings: FakePipeline(store, brain))
    assert ok and "autopilot is off" in gw.finished[0]["log"]


def test_checkpoint_pushes_only_new_changes(tmp_path):
    pushed = []
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "a.json").write_text("1")
    cp = jobs.Checkpoint(tmp_path, "acme", {"a.json": "1"}, lambda action, **kw: pushed.append(kw["files"]) or {},
                         every=0)
    assert cp.flush() == 0 and pushed == []
    (tmp_path / "acme" / "b.jsonl").write_text("x")
    assert cp.flush() == 1 and pushed[-1] == [{"path": "b.jsonl", "content": "x"}]
    assert cp.flush() == 0                                   # already sent
    (tmp_path / "acme" / "b.jsonl").write_text("xy")
    assert cp.flush() == 1 and pushed[-1][0]["content"] == "xy"
