import httpx2 as httpx

from gtm import worker_env


def test_fetch_uses_github_identity_and_filters_names(monkeypatch):
    seen = {}

    def fake_get(url, params, headers, timeout):
        seen["audience"] = params["audience"]
        return httpx.Response(200, json={"value": "oidc-jwt"}, request=httpx.Request("GET", url))

    def fake_post(url, json, timeout, headers):
        seen["auth"] = headers["Authorization"]
        return httpx.Response(200, json={
            "keys": [{"name": "TREG_API_KEY", "value": "abc12345"}, {"name": "bad name", "value": "x"}],
            "settings": [{"key": "GTM_TREG_MAX_COST_PER_1000", "value": "8"}],
        })

    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://token.example")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "t")
    monkeypatch.setenv("GTM_WORKER_URL", "https://fn.example")
    monkeypatch.setattr(worker_env.httpx, "get", fake_get)
    monkeypatch.setattr(worker_env.httpx, "post", fake_post)
    assert worker_env.fetch() == {"TREG_API_KEY": "abc12345", "GTM_TREG_MAX_COST_PER_1000": "8"}
    assert seen == {"audience": "gtm-engine-worker", "auth": "Bearer oidc-jwt"}
